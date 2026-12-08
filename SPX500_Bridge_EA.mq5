//+------------------------------------------------------------------+
//| SPX500_Bridge_EA.mq5  - executes bridge signals, manages TP/SL   |
//| and the ONE-TIME opposite recovery trade. Sends live telemetry,  |
//| money risk cutoffs, custom colored arrows for Initial/Recovery/  |
//| TP/SL, MT5 timeframe sync, and /lite Reset Day command support.  |
//| Allow WebRequest for your server URL:                            |
//|   Tools > Options > Expert Advisors > Allow WebRequest           |
//+------------------------------------------------------------------+
#property copyright "SPX500 UT+Supertrend bridge"
#property version   "2.39"
#include <Trade\Trade.mqh>

input string InpBotId        = "normal";                       // bridge bot id ("normal" or "shadow7")
input string InpServerUrl    = "http://127.0.0.1:8000";        // bridge base URL (no trailing slash)
input string InpEaKey        = "T2cH2o43u33eaJpGiHS876TMtKv5J7ng"; // = EA_KEY on server
input string InpSymbol       = "SPX500";                       // EXACT Octa symbol - verify in Market Watch
input double InpPointSize    = 1.0;      // price units per strategy "point" - VERIFY with client/broker
input int    InpResetHourIST = 19;       // trading-day reset hour (IST) - must match server RESET_HOUR_IST
input int    InpStartMinIST  = 0;        // fallback start, minutes after midnight IST (auto-synced from /lite)
input int    InpEndMinIST    = 1439;     // fallback end (23:59)
input double InpMaxSpreadPts = 3.0;      // max spread in strategy points (0 = no check)
input int    InpDeviation    = 50;       // max slippage (broker points)
input int    InpRetries      = 3;        // order retries on reject/requote
input double InpMaxLossMoney = 0.0;      // EMERGENCY cutoff in account currency (0 = DISABLED). CLIENT MUST DECIDE.
input bool   InpRecoverMissedOnRestart = false; // if initial SL hit while EA offline: false = lock day, true = open recovery late
input long   InpMagic        = 50050001;
input int    InpPollSeconds  = 2;

CTrade trade;
double s_tp=50, s_sl=11.5, s_rtp=48.5, s_rsl=0, s_ilot=0, s_rlot=0;
double s_dloss=0, s_dprof=0, s_maxlot=1.0, s_today_pl=0, s_maxspread=3.0;
int    s_max_trades=1, s_wstart=0, s_wend=1439;
string s_tf="M5";
bool   s_auto=false, s_stop=false, s_pclose=true, s_synced_history=false;

//---------------- persistent state ----------------
string GV(string k){ return "SPXB_"+IntegerToString((long)AccountInfoInteger(ACCOUNT_LOGIN))+"_"+IntegerToString(InpMagic)+"_"+k; }
string ObjPrefix(){ return "SPXB_"+IntegerToString(InpMagic)+"_"; }
double gget(string k){ return GlobalVariableCheck(GV(k)) ? GlobalVariableGet(GV(k)) : 0.0; }
void   gset(string k,double v){ GlobalVariableSet(GV(k),v); }

//---------------- helpers ----------------
string UrlEnc(string s){
   StringReplace(s,"%","%25"); StringReplace(s,"&","%26"); StringReplace(s,"=","%3D");
   StringReplace(s," ","%20"); StringReplace(s,"+","%2B"); StringReplace(s,"|","%7C");
   StringReplace(s,";","%3B"); return s;
}
string Http(string method,string path,string body){
   char post[], res[]; string rh;
   if(body!="") StringToCharArray(body,post,0,StringLen(body),CP_UTF8); else ArrayResize(post,0);
   string headers="Content-Type: application/x-www-form-urlencoded\r\nX-EA-Key: "+InpEaKey+"\r\n";
   int code=WebRequest(method,InpServerUrl+path,headers,5000,post,res,rh);
   if(code==-1){ Print("WebRequest failed, err=",GetLastError()," (is URL allowed in Options?)"); return ""; }
   if(code!=200) return "";
   return CharArrayToString(res,0,-1,CP_UTF8);
}
void Notify(string type,string detail){
   Print("[",InpBotId,"/",type,"] ",detail);
   Http("POST","/event","bot="+UrlEnc(InpBotId)+"&type="+UrlEnc(type)+"&detail="+UrlEnc(detail));
}
string GetVal(string body,string key){
   string lines[]; int n=StringSplit(body,'\n',lines);
   for(int i=0;i<n;i++){
      StringTrimRight(lines[i]); StringTrimLeft(lines[i]);
      if(StringFind(lines[i],key+"=")==0) return StringSubstr(lines[i],StringLen(key)+1);
   }
   return "";
}
datetime IstNow(){ return TimeGMT()+19800; }
double TradingDayKey(){
   MqlDateTime d; TimeToStruct(IstNow()-InpResetHourIST*3600,d);
   return d.year*10000+d.mon*100+d.day;
}
bool InWindow(){
   MqlDateTime d; TimeToStruct(IstNow(),d); int m=d.hour*60+d.min;
   if(s_wstart<=s_wend) return (m>=s_wstart && m<=s_wend);
   return (m>=s_wstart || m<=s_wend);
}
int VolDigits(double step){ int d=0; while(d<8 && MathAbs(step*MathPow(10,d)-MathRound(step*MathPow(10,d)))>1e-9) d++; return d; }

ENUM_TIMEFRAMES ParseTf(string tf){
   if(tf=="M1")  return PERIOD_M1;
   if(tf=="M15") return PERIOD_M15;
   if(tf=="M30") return PERIOD_M30;
   if(tf=="H1")  return PERIOD_H1;
   if(tf=="H4")  return PERIOD_H4;
   if(tf=="D1")  return PERIOD_D1;
   return PERIOD_M5;
}
string TfToStr(ENUM_TIMEFRAMES p){
   if(p==PERIOD_M1)  return "M1";
   if(p==PERIOD_M15) return "M15";
   if(p==PERIOD_M30) return "M30";
   if(p==PERIOD_H1)  return "H1";
   if(p==PERIOD_H4)  return "H4";
   if(p==PERIOD_D1)  return "D1";
   return "M5";
}

void DrawTradeArrow(string tag,datetime t,double px,color clr,string label,int arrowCode,bool above,bool isExit=false){
   if(px<=0) return;
   string pfx=ObjPrefix();
   string aName=pfx+tag+"_A", lName=pfx+tag+"_T";
   ObjectDelete(0,aName); ObjectDelete(0,lName);
   if(ObjectCreate(0,aName,OBJ_ARROW,0,t,px)){
      ObjectSetInteger(0,aName,OBJPROP_ARROWCODE,arrowCode);
      ObjectSetInteger(0,aName,OBJPROP_COLOR,clr);
      ObjectSetInteger(0,aName,OBJPROP_WIDTH,1);
      ObjectSetInteger(0,aName,OBJPROP_BACK,false);
      ObjectSetInteger(0,aName,OBJPROP_SELECTABLE,false);
      ObjectSetInteger(0,aName,OBJPROP_ANCHOR,above?ANCHOR_BOTTOM:ANCHOR_TOP);
      ObjectSetString(0,aName,OBJPROP_TOOLTIP,label);
   }
   double offset=SymbolInfoDouble(InpSymbol,SYMBOL_POINT)*(isExit?18.0:7.0);
   double lPx=above?(px+offset):(px-offset);
   if(ObjectCreate(0,lName,OBJ_TEXT,0,t,lPx)){
      ObjectSetString(0,lName,OBJPROP_TEXT," "+label);
      ObjectSetString(0,lName,OBJPROP_FONT,"Arial");
      ObjectSetInteger(0,lName,OBJPROP_COLOR,clr);
      ObjectSetInteger(0,lName,OBJPROP_FONTSIZE,7);
      ObjectSetInteger(0,lName,OBJPROP_BACK,false);
      ObjectSetInteger(0,lName,OBJPROP_SELECTABLE,false);
      ObjectSetInteger(0,lName,OBJPROP_ANCHOR,ANCHOR_LEFT);
   }
   ChartRedraw(0);
}

void DrawHistoryArrowForDeal(ulong dealId){
   if(!HistoryDealSelect(dealId)) return;
   ulong pid=(ulong)HistoryDealGetInteger(dealId,DEAL_POSITION_ID);
   long entryType=HistoryDealGetInteger(dealId,DEAL_ENTRY);
   long dealType=HistoryDealGetInteger(dealId,DEAL_TYPE);
   long dealMagic=HistoryDealGetInteger(dealId,DEAL_MAGIC);
   long reason=HistoryDealGetInteger(dealId,DEAL_REASON);
   double px=HistoryDealGetDouble(dealId,DEAL_PRICE);
   double net=HistoryDealGetDouble(dealId,DEAL_PROFIT)+HistoryDealGetDouble(dealId,DEAL_COMMISSION)+HistoryDealGetDouble(dealId,DEAL_SWAP);
   datetime ts=(datetime)HistoryDealGetInteger(dealId,DEAL_TIME);
   string cmt=HistoryDealGetString(dealId,DEAL_COMMENT);

   string role="MANAGED"; long entryMagic=dealMagic;
   if(cmt=="SPXB_REC") role="RECOVERY";
   else if(cmt=="SPXB_INIT") role="INITIAL";
   if(pid!=0 && HistorySelectByPosition(pid)){
      for(int i=0;i<HistoryDealsTotal();i++){
         ulong d=HistoryDealGetTicket(i);
         if(HistoryDealGetInteger(d,DEAL_ENTRY)==DEAL_ENTRY_IN){
            entryMagic=HistoryDealGetInteger(d,DEAL_MAGIC);
            string ec=HistoryDealGetString(d,DEAL_COMMENT);
            if(ec=="SPXB_REC") role="RECOVERY";
            else if(ec=="SPXB_INIT") role="INITIAL";
            break;
         }
      }
   }
   if(dealMagic!=InpMagic && entryMagic!=InpMagic && pid!=(ulong)gget("init_pid") && pid!=(ulong)gget("rec_pid")) return;

   bool arrowUp=(dealType==DEAL_TYPE_BUY);
   if(entryType==DEAL_ENTRY_IN){
      bool isRec=(role=="RECOVERY");
      color clr=isRec?clrOrange:clrDodgerBlue;
      string tag=(isRec?"REC_OPEN_":"INIT_OPEN_")+(string)pid;
      string lbl=(isRec?"REC":"INIT");
      DrawTradeArrow(tag,ts,px,clr,lbl,(arrowUp?233:234),!arrowUp,false);
   }
   else if(entryType==DEAL_ENTRY_OUT){
      bool isRec=(role=="RECOVERY");
      string tagPrefix=isRec?"REC":"INIT";
      color tpClr=isRec?clrGold:clrLimeGreen;
      color exitClr=(reason==DEAL_REASON_TP)?tpClr:((reason==DEAL_REASON_SL)?clrRed:clrMagenta);
      string rsnLbl=(reason==DEAL_REASON_TP)?(isRec?"REC TP":"TP"):((reason==DEAL_REASON_SL)?"SL":"EXIT");
      string lbl=rsnLbl+" "+(net>=0?"+":"")+DoubleToString(net,1);
      DrawTradeArrow(tagPrefix+"_EXIT_"+(string)pid+"_"+(string)dealId,ts,px,exitClr,lbl,(arrowUp?233:234),arrowUp,true);
   }
}

void DrawRecentHistoryArrows(){
   ObjectsDeleteAll(0,ObjPrefix());
   datetime to=TimeCurrent()+3600, from=to-7*86400;
   if(!HistorySelect(from,to)) return;
   ulong deals[]; int cnt=0;
   int total=HistoryDealsTotal();
   for(int i=0;i<total;i++){
      ulong d=HistoryDealGetTicket(i);
      if(d==0) continue;
      if(HistoryDealGetString(d,DEAL_SYMBOL)!=InpSymbol) continue;
      long et=HistoryDealGetInteger(d,DEAL_ENTRY);
      if(et!=DEAL_ENTRY_IN && et!=DEAL_ENTRY_OUT) continue;
      ArrayResize(deals,cnt+1);
      deals[cnt++]=d;
   }
   for(int j=0;j<cnt;j++) DrawHistoryArrowForDeal(deals[j]);
}

int CountManaged(){
   int n=0;
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if(PositionGetString(POSITION_SYMBOL)==InpSymbol && PositionGetInteger(POSITION_MAGIC)==InpMagic) n++;
   }
   return n;
}
bool IsPidOpen(ulong pid){
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if((ulong)PositionGetInteger(POSITION_IDENTIFIER)==pid) return true;
   }
   return false;
}
double ManagedFloating(){
   double p=0;
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if(PositionGetString(POSITION_SYMBOL)==InpSymbol && PositionGetInteger(POSITION_MAGIC)==InpMagic)
         p+=PositionGetDouble(POSITION_PROFIT)+PositionGetDouble(POSITION_SWAP);
   }
   return p;
}
void CloseAllManaged(){
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if(PositionGetString(POSITION_SYMBOL)==InpSymbol && PositionGetInteger(POSITION_MAGIC)==InpMagic){
         trade.SetExpertMagicNumber(InpMagic);
         if(!trade.PositionClose(t,InpDeviation)) Notify("CLOSE_FAILED","ticket "+(string)t+" ret "+(string)trade.ResultRetcode());
      }
   }
}

bool GetOpenPosSummary(ulong pid,double &entryPx,double &slPx,double &tpPx){
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if((ulong)PositionGetInteger(POSITION_IDENTIFIER)==pid){
         entryPx=PositionGetDouble(POSITION_PRICE_OPEN);
         slPx=PositionGetDouble(POSITION_SL);
         tpPx=PositionGetDouble(POSITION_TP);
         return true;
      }
   }
   return false;
}

//---------------- order placement ----------------
bool OpenTrade(bool buy,double lot,double tpPts,double slPts,string cmt,ulong &pid,double &outEntry,double &outSl,double &outTp,string &err){
   pid=0; outEntry=0; outSl=0; outTp=0; string sym=InpSymbol;
   if(!SymbolSelect(sym,true)){ err="symbol_unavailable"; return false; }
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) || !MQLInfoInteger(MQL_TRADE_ALLOWED)){ err="algo_trading_disabled"; return false; }
   if(SymbolInfoInteger(sym,SYMBOL_TRADE_MODE)!=SYMBOL_TRADE_MODE_FULL){ err="symbol_not_tradable_now"; return false; }
   double vmin=SymbolInfoDouble(sym,SYMBOL_VOLUME_MIN), vmax=SymbolInfoDouble(sym,SYMBOL_VOLUME_MAX), vstep=SymbolInfoDouble(sym,SYMBOL_VOLUME_STEP);
   double l=NormalizeDouble(MathFloor(lot/vstep+1e-9)*vstep,VolDigits(vstep));
   if(lot<=0 || l<vmin || l>vmax){ err="lot_invalid("+DoubleToString(lot,2)+" min "+DoubleToString(vmin,2)+" max "+DoubleToString(vmax,2)+")"; return false; }
   if(s_maxlot>0 && l>s_maxlot){ err="lot_exceeds_max_lot("+DoubleToString(l,2)+" > "+DoubleToString(s_maxlot,2)+")"; return false; }
   int digits=(int)SymbolInfoInteger(sym,SYMBOL_DIGITS); double point=SymbolInfoDouble(sym,SYMBOL_POINT);
   double stopsLvl=SymbolInfoInteger(sym,SYMBOL_TRADE_STOPS_LEVEL)*point;
   trade.SetExpertMagicNumber(InpMagic); trade.SetDeviationInPoints(InpDeviation); trade.SetTypeFillingBySymbol(sym);
   for(int a=0;a<=InpRetries;a++){
      double ask=SymbolInfoDouble(sym,SYMBOL_ASK), bid=SymbolInfoDouble(sym,SYMBOL_BID);
      if(ask<=0||bid<=0){ err="no_quote"; Sleep(500); continue; }
      if(s_maxspread>0 && (ask-bid)/InpPointSize>s_maxspread){ err="spread_too_wide"; Sleep(500); continue; }
      double px=buy?ask:bid, refPx=buy?bid:ask;
      double tp=buy?px+tpPts*InpPointSize:px-tpPts*InpPointSize;
      double sl=0; if(slPts>0) sl=buy?px-slPts*InpPointSize:px+slPts*InpPointSize;
      if(MathAbs(tp-refPx)<stopsLvl || (sl>0 && MathAbs(refPx-sl)<stopsLvl)){ err="stops_level_violation"; return false; }
      double m=0; if(OrderCalcMargin(buy?ORDER_TYPE_BUY:ORDER_TYPE_SELL,sym,l,px,m) && m>AccountInfoDouble(ACCOUNT_MARGIN_FREE)){ err="insufficient_margin"; return false; }
      tp=NormalizeDouble(tp,digits); sl=NormalizeDouble(sl,digits);
      bool ok=buy?trade.Buy(l,sym,0,sl,tp,cmt):trade.Sell(l,sym,0,sl,tp,cmt);
      uint rc=trade.ResultRetcode();
      if(ok && (rc==TRADE_RETCODE_DONE || rc==TRADE_RETCODE_PLACED)){
         ulong deal=trade.ResultDeal();
         if(deal>0 && HistoryDealSelect(deal)) pid=(ulong)HistoryDealGetInteger(deal,DEAL_POSITION_ID);
         if(pid==0){ for(int i=PositionsTotal()-1;i>=0;i--){ ulong t=PositionGetTicket(i); if(t==0) continue;
            if(PositionGetString(POSITION_SYMBOL)==sym && PositionGetInteger(POSITION_MAGIC)==InpMagic) pid=(ulong)PositionGetInteger(POSITION_IDENTIFIER);} }
         outEntry=px; outSl=sl; outTp=tp;
         if(pid>0) GetOpenPosSummary(pid,outEntry,outSl,outTp);
         return true;
      }
      err="retcode_"+(string)rc+"_"+trade.ResultRetcodeDescription();
      if(rc==TRADE_RETCODE_NO_MONEY || rc==TRADE_RETCODE_INVALID_VOLUME || rc==TRADE_RETCODE_TRADE_DISABLED || rc==TRADE_RETCODE_MARKET_CLOSED) return false;
      Sleep(500);
   }
   return false;
}

//---------------- state machine & telemetry ----------------
void ResetDay(double key){
   gset("day",key); gset("init_used",0); gset("init_count",0); gset("init_handled",0); gset("init_pid",0); gset("init_dir",0);
   gset("init_sl",0); gset("init_tp",0);
   gset("rec_used",0); gset("rec_handled",0); gset("rec_pid",0); gset("rec_sl",0); gset("rec_tp",0);
   gset("complete",0); gset("locked",0);
}
void CheckRollover(){
   double key=TradingDayKey();
   if(gget("day")==key) return;
   if(CountManaged()>0){ return; }   // never lose track of an open (possibly no-SL) position
   ResetDay(key);
   Print("New trading day ",(string)key,": counters reset");
}
string StatusStr(){
   if(gget("locked")==1) return "LOCKED";
   if(gget("complete")==1) return "COMPLETE";
   if(gget("rec_used")==1 && gget("rec_handled")==0) return "RECOVERY_OPEN";
   if(gget("init_used")==1 && gget("init_handled")==0) return "INITIAL_OPEN";
   return "WAITING";
}
string PosStr(){
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if(PositionGetString(POSITION_SYMBOL)==InpSymbol && PositionGetInteger(POSITION_MAGIC)==InpMagic)
         return (PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY?"BUY":"SELL")+":"+DoubleToString(PositionGetDouble(POSITION_VOLUME),2)+":"+DoubleToString(PositionGetDouble(POSITION_PRICE_OPEN),2)+":"+(string)t;
   }
   return "";
}
long BrokerOffsetSec(){
   return (long)(MathRound(((double)TimeCurrent() - (double)TimeGMT()) / 900.0) * 900.0);
}
long BrokerToUtc(datetime t){
   return (long)t - BrokerOffsetSec();
}
string PositionsPayload(){
   string out=""; int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   ulong initPid=(ulong)gget("init_pid"), recPid=(ulong)gget("rec_pid");
   for(int i=PositionsTotal()-1;i>=0;i--){
      ulong t=PositionGetTicket(i); if(t==0) continue;
      if(PositionGetString(POSITION_SYMBOL)!=InpSymbol || PositionGetInteger(POSITION_MAGIC)!=InpMagic) continue;
      ulong pid=(ulong)PositionGetInteger(POSITION_IDENTIFIER);
      string role=(pid!=0 && pid==recPid)?"RECOVERY":((pid!=0 && pid==initPid)?"INITIAL":"MANAGED");
      string dir=(PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY)?"BUY":"SELL";
      string row=(string)t+"|"+InpSymbol+"|"+dir+"|"+DoubleToString(PositionGetDouble(POSITION_VOLUME),2)
         +"|"+DoubleToString(PositionGetDouble(POSITION_PRICE_OPEN),digits)
         +"|"+DoubleToString(PositionGetDouble(POSITION_PRICE_CURRENT),digits)
         +"|"+DoubleToString(PositionGetDouble(POSITION_SL),digits)
         +"|"+DoubleToString(PositionGetDouble(POSITION_TP),digits)
         +"|"+DoubleToString(PositionGetDouble(POSITION_PROFIT),2)
         +"|"+DoubleToString(PositionGetDouble(POSITION_SWAP),2)
         +"|"+(string)BrokerToUtc((datetime)PositionGetInteger(POSITION_TIME))
         +"|"+role;
      if(out!="") out+=";";
      out+=row;
   }
   return out;
}
string CandlesPayload(string tfStr){
   MqlRates rates[]; ArraySetAsSeries(rates,false);
   int n=CopyRates(InpSymbol,ParseTf(tfStr),0,150,rates);
   if(n<=0) return "";
   int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   string out="";
   for(int i=0;i<n;i++){
      string bar=(string)BrokerToUtc(rates[i].time)
         +"|"+DoubleToString(rates[i].open,digits)
         +"|"+DoubleToString(rates[i].high,digits)
         +"|"+DoubleToString(rates[i].low,digits)
         +"|"+DoubleToString(rates[i].close,digits);
      if(out!="") out+=";";
      out+=bar;
   }
   return out;
}
string PollPayload(){
   int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   double ask=SymbolInfoDouble(InpSymbol,SYMBOL_ASK), bid=SymbolInfoDouble(InpSymbol,SYMBOL_BID);
   double spread=(ask>0 && bid>0 && InpPointSize>0) ? (ask-bid)/InpPointSize : 0.0;
   int algo=(TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) && MQLInfoInteger(MQL_TRADE_ALLOWED)) ? 1 : 0;
   return "bot="+UrlEnc(InpBotId)
      +"&margin_mode="+(string)AccountInfoInteger(ACCOUNT_MARGIN_MODE)
      +"&st="+UrlEnc(StatusStr())
      +"&pos="+UrlEnc(PosStr())
      +"&bal="+DoubleToString(AccountInfoDouble(ACCOUNT_BALANCE),2)
      +"&eq="+DoubleToString(AccountInfoDouble(ACCOUNT_EQUITY),2)
      +"&fm="+DoubleToString(AccountInfoDouble(ACCOUNT_MARGIN_FREE),2)
      +"&ml="+DoubleToString(AccountInfoDouble(ACCOUNT_MARGIN_LEVEL),2)
      +"&fpl="+DoubleToString(ManagedFloating(),2)
      +"&afpl="+DoubleToString(AccountInfoDouble(ACCOUNT_PROFIT),2)
      +"&bid="+DoubleToString(bid,digits)
      +"&ask="+DoubleToString(ask,digits)
      +"&digits="+(string)digits
      +"&spread_pts="+DoubleToString(spread,2)
      +"&max_spread="+DoubleToString(s_maxspread,2)
      +"&ea_win_start="+(string)s_wstart
      +"&ea_win_end="+(string)s_wend
      +"&algo="+(string)algo
      +"&init_dir="+(string)((int)gget("init_dir"))
      +"&init_pid="+(string)((ulong)gget("init_pid"))
      +"&rec_pid="+(string)((ulong)gget("rec_pid"))
      +"&tf="+UrlEnc(s_tf)
      +"&positions="+UrlEnc(PositionsPayload())
      +"&candles="+UrlEnc(CandlesPayload(s_tf));
}

void ExecuteCommand(string cmdIdStr,string action,string ticketStr,string slStr,string tpStr){
   long cid=StringToInteger(cmdIdStr);
   if(cid<=0 || cid<=(long)gget("last_cmd")) return;
   gset("last_cmd",(double)cid);
   if(action=="RESET_DAY"){
      if(CountManaged()>0){ Notify("cmd_result",(string)cid+"|ERR|close_positions_first"); return; }
      ResetDay(TradingDayKey());
      Notify("cmd_result",(string)cid+"|OK|day_reset");
      return;
   }
   ulong ticket=(ulong)StringToInteger(ticketStr);
   if(ticket==0 || !PositionSelectByTicket(ticket)){
      Notify("cmd_result",(string)cid+"|ERR|position_not_found"); return;
   }
   if(PositionGetString(POSITION_SYMBOL)!=InpSymbol || PositionGetInteger(POSITION_MAGIC)!=InpMagic){
      Notify("cmd_result",(string)cid+"|ERR|not_managed_by_ea"); return;
   }
   ulong pid=(ulong)PositionGetInteger(POSITION_IDENTIFIER);
   trade.SetExpertMagicNumber(InpMagic); trade.SetDeviationInPoints(InpDeviation);
   if(action=="CLOSE"){
      if(trade.PositionClose(ticket,InpDeviation))
         Notify("cmd_result",(string)cid+"|OK|closed_"+(string)ticket);
      else
         Notify("cmd_result",(string)cid+"|ERR|close_ret_"+(string)trade.ResultRetcode()+"_"+trade.ResultRetcodeDescription());
      return;
   }
   if(action=="MODIFY"){
      int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
      double nsl=NormalizeDouble(StringToDouble(slStr),digits);
      double ntp=NormalizeDouble(StringToDouble(tpStr),digits);
      if(trade.PositionModify(ticket,nsl,ntp)){
         if(pid!=0 && pid==(ulong)gget("init_pid")){ gset("init_sl",nsl); gset("init_tp",ntp); }
         if(pid!=0 && pid==(ulong)gget("rec_pid")) { gset("rec_sl",nsl);  gset("rec_tp",ntp); }
         Notify("cmd_result",(string)cid+"|OK|modified_"+(string)ticket+"_SL_"+DoubleToString(nsl,digits)+"_TP_"+DoubleToString(ntp,digits));
      } else {
         Notify("cmd_result",(string)cid+"|ERR|modify_ret_"+(string)trade.ResultRetcode()+"_"+trade.ResultRetcodeDescription());
      }
      return;
   }
   Notify("cmd_result",(string)cid+"|ERR|unknown_action");
}

void OpenRecovery(){
   if(gget("rec_used")==1) return;                 // recovery allowed ONCE only
   if(gget("locked")==1 || s_stop){ Notify("RECOVERY_SKIPPED","day locked or emergency stop active"); return; }
   gset("rec_used",1); gset("rec_handled",0); gset("rec_pid",0);
   bool buy=(gget("init_dir")<0);                  // opposite of initial
   ulong pid; double entry,sl,tp; string err;
   if(!OpenTrade(buy,s_rlot,s_rtp,s_rsl,"SPXB_REC",pid,entry,sl,tp,err)){
      gset("rec_handled",1); gset("locked",1);
      Notify("RECOVERY_FAILED","day locked, no retry beyond configured attempts: "+err); return;
   }
   gset("rec_pid",(double)pid); gset("rec_sl",sl); gset("rec_tp",tp);
   DrawTradeArrow("REC_OPEN_"+(string)pid,TimeCurrent(),entry,clrOrange,"REC",(buy?233:234),!buy,false);
   int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   Notify("trade_opened","RECOVERY|"+(buy?"BUY":"SELL")+"|"+InpSymbol+"|"+DoubleToString(s_rlot,2)
      +"|"+DoubleToString(entry,digits)+"|"+DoubleToString(sl,digits)+"|"+DoubleToString(tp,digits)+"|"+(string)pid);
}

void ProcessClose(ulong pid,long reason,bool missed){
   int usedCount=(int)MathMax(gget("init_count"),gget("init_used"));
   if(pid!=0 && pid==(ulong)gget("init_pid") && gget("init_handled")==0){
      gset("init_handled",1);
      if(reason==DEAL_REASON_TP){
         if(usedCount>=s_max_trades) gset("complete",1);
         Notify("INITIAL_TP","initial trade hit TP - "+(usedCount>=s_max_trades?"day complete":"slot ready"));
      }
      else if(reason==DEAL_REASON_SL){
         Notify("INITIAL_SL","initial trade hit SL");
         if(missed && !InpRecoverMissedOnRestart){ gset("locked",1); Notify("DAY_LOCKED","SL occurred while EA offline; recovery NOT opened (input setting)"); }
         else OpenRecovery();
      }
      else { gset("locked",1); Notify("DAY_LOCKED","initial closed by other reason ("+(string)reason+") - no further trades today"); }
   }
   else if(pid!=0 && pid==(ulong)gget("rec_pid") && gget("rec_handled")==0){
      gset("rec_handled",1);
      if(usedCount>=s_max_trades) gset("complete",1);
      Notify("RECOVERY_CLOSED","recovery closed (reason "+(string)reason+") - "+(usedCount>=s_max_trades?"day complete":"slot ready"));
   }
}

void ReportClosedDeal(ulong dealId,ulong pid,long exitMagic,double vol,double exitPx,double profit,double comm,double swap,long reason,datetime closeTs){
   int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   double entryPx=0; datetime openTs=closeTs; string dir="BUY", entryCmt=""; long entryMagic=0;
   if(pid!=0 && HistorySelectByPosition(pid)){
      for(int i=0;i<HistoryDealsTotal();i++){
         ulong d=HistoryDealGetTicket(i);
         if(HistoryDealGetInteger(d,DEAL_ENTRY)==DEAL_ENTRY_IN){
            entryPx=HistoryDealGetDouble(d,DEAL_PRICE);
            openTs=(datetime)HistoryDealGetInteger(d,DEAL_TIME);
            dir=(HistoryDealGetInteger(d,DEAL_TYPE)==DEAL_TYPE_BUY)?"BUY":"SELL";
            entryMagic=HistoryDealGetInteger(d,DEAL_MAGIC);
            entryCmt=HistoryDealGetString(d,DEAL_COMMENT);
            break;
         }
      }
   }
   bool isOurs=(exitMagic==InpMagic || entryMagic==InpMagic || (pid!=0 && (pid==(ulong)gget("init_pid") || pid==(ulong)gget("rec_pid"))));
   if(!isOurs) return;
   string role="MANAGED";
   if(pid!=0 && pid==(ulong)gget("rec_pid")) role="RECOVERY";
   else if(pid!=0 && pid==(ulong)gget("init_pid")) role="INITIAL";
   else if(entryCmt=="SPXB_REC") role="RECOVERY";
   else if(entryCmt=="SPXB_INIT") role="INITIAL";
   double slPx=(role=="RECOVERY")?gget("rec_sl"):gget("init_sl");
   double tpPx=(role=="RECOVERY")?gget("rec_tp"):gget("init_tp");
   string detail=(string)dealId+"|"+(string)pid+"|"+InpSymbol+"|"+dir+"|"+role+"|"+DoubleToString(vol,2)
      +"|"+DoubleToString(entryPx,digits)+"|"+DoubleToString(exitPx,digits)
      +"|"+DoubleToString(profit,2)+"|"+DoubleToString(comm,2)+"|"+DoubleToString(swap,2)
      +"|"+(string)reason+"|"+(string)BrokerToUtc(openTs)+"|"+(string)BrokerToUtc(closeTs)
      +"|"+DoubleToString(slPx,digits)+"|"+DoubleToString(tpPx,digits);
   Http("POST","/event","bot="+UrlEnc(InpBotId)+"&type=trade_closed&detail="+UrlEnc(detail));
}

void ReportExitDeal(ulong dealId){
   if(!HistoryDealSelect(dealId)) return;
   ulong pid=(ulong)HistoryDealGetInteger(dealId,DEAL_POSITION_ID);
   long exitMagic=HistoryDealGetInteger(dealId,DEAL_MAGIC);
   long reason=HistoryDealGetInteger(dealId,DEAL_REASON);
   double vol=HistoryDealGetDouble(dealId,DEAL_VOLUME);
   double exitPx=HistoryDealGetDouble(dealId,DEAL_PRICE);
   double profit=HistoryDealGetDouble(dealId,DEAL_PROFIT);
   double comm=HistoryDealGetDouble(dealId,DEAL_COMMISSION);
   double swap=HistoryDealGetDouble(dealId,DEAL_SWAP);
   datetime closeTs=(datetime)HistoryDealGetInteger(dealId,DEAL_TIME);
   ReportClosedDeal(dealId,pid,exitMagic,vol,exitPx,profit,comm,swap,reason,closeTs);
}

void SyncRecentClosedDeals(){
   datetime to=TimeCurrent()+3600, from=to-7*86400;
   if(!HistorySelect(from,to)) return;
   ulong outDeals[]; int cnt=0;
   int total=HistoryDealsTotal();
   for(int i=0;i<total;i++){
      ulong d=HistoryDealGetTicket(i);
      if(d==0) continue;
      if(HistoryDealGetString(d,DEAL_SYMBOL)!=InpSymbol) continue;
      if(HistoryDealGetInteger(d,DEAL_ENTRY)!=DEAL_ENTRY_OUT) continue;
      ArrayResize(outDeals,cnt+1);
      outDeals[cnt++]=d;
   }
   for(int j=0;j<cnt;j++) ReportExitDeal(outDeals[j]);
}

void OnTradeTransaction(const MqlTradeTransaction &t,const MqlTradeRequest &r,const MqlTradeResult &res){
   if(t.type!=TRADE_TRANSACTION_DEAL_ADD) return;
   if(!HistoryDealSelect(t.deal)) return;
   if(HistoryDealGetString(t.deal,DEAL_SYMBOL)!=InpSymbol) return;
   if(HistoryDealGetInteger(t.deal,DEAL_ENTRY)!=DEAL_ENTRY_OUT) return;
   // Capture all exit deal fields BEFORE HistorySelectByPosition switches cache
   ulong pid=(ulong)HistoryDealGetInteger(t.deal,DEAL_POSITION_ID);
   long exitMagic=HistoryDealGetInteger(t.deal,DEAL_MAGIC);
   long dealType=HistoryDealGetInteger(t.deal,DEAL_TYPE);
   long reason=HistoryDealGetInteger(t.deal,DEAL_REASON);
   double vol=HistoryDealGetDouble(t.deal,DEAL_VOLUME);
   double exitPx=HistoryDealGetDouble(t.deal,DEAL_PRICE);
   double profit=HistoryDealGetDouble(t.deal,DEAL_PROFIT);
   double comm=HistoryDealGetDouble(t.deal,DEAL_COMMISSION);
   double swap=HistoryDealGetDouble(t.deal,DEAL_SWAP);
   datetime closeTs=(datetime)HistoryDealGetInteger(t.deal,DEAL_TIME);
   bool isRec=(pid!=0 && pid==(ulong)gget("rec_pid"));
   bool isOurs=(exitMagic==InpMagic || (pid!=0 && (pid==(ulong)gget("init_pid") || isRec)));
   ReportClosedDeal(t.deal,pid,exitMagic,vol,exitPx,profit,comm,swap,reason,closeTs);
   if(isOurs && !IsPidOpen(pid)){
      double net=profit+comm+swap;
      color tpClr=isRec?clrGold:clrLimeGreen;
      color exitClr=(reason==DEAL_REASON_TP)?tpClr:((reason==DEAL_REASON_SL)?clrRed:clrMagenta);
      string tagPrefix=isRec?"REC":"INIT";
      string rsnLbl=(reason==DEAL_REASON_TP)?(isRec?"REC TP":"TP"):((reason==DEAL_REASON_SL)?"SL":"EXIT");
      string lbl=rsnLbl+" "+(net>=0?"+":"")+DoubleToString(net,1);
      bool arrowUp=(dealType==DEAL_TYPE_BUY);
      DrawTradeArrow(tagPrefix+"_EXIT_"+(string)pid+"_"+(string)t.deal,closeTs,exitPx,exitClr,lbl,(arrowUp?233:234),arrowUp,true);
      ProcessClose(pid,reason,false);
   }
}

void HandleSignal(string id,string dir){
   CheckRollover();
   int usedCount=(int)MathMax(gget("init_count"),gget("init_used"));
   string why="";
   if(!s_auto) why="auto_off";
   else if(s_stop) why="emergency_stop";
   else if(gget("locked")==1) why="day_locked";
   else if(gget("init_used")==1 && gget("init_handled")==0) why="initial_cycle_active";
   else if(gget("rec_used")==1 && gget("rec_handled")==0) why="recovery_cycle_active";
   else if(usedCount>=s_max_trades) why=(s_max_trades<=1?"initial_already_used":"daily_trade_limit_reached");
   else if(s_dloss>0 && s_today_pl<=-s_dloss) why="daily_loss_limit_reached";
   else if(s_dprof>0 && s_today_pl>=s_dprof) why="daily_profit_target_reached";
   else if(!InWindow()) why="outside_window";
   else if(CountManaged()>0) why="position_open";
   if(why!=""){ Notify("signal_result",id+"|IGNORED:"+why); return; }
   gset("init_count",usedCount+1); gset("init_used",1); gset("init_pid",0); gset("init_handled",0); gset("init_dir",dir=="BUY"?1:-1);  // persist BEFORE sending
   gset("rec_used",0); gset("rec_handled",0); gset("rec_pid",0); gset("rec_sl",0); gset("rec_tp",0); gset("complete",0);
   ulong pid; double entry,sl,tp; string err;
   bool isBuy=(dir=="BUY");
   if(!OpenTrade(isBuy,s_ilot,s_tp,s_sl,"SPXB_INIT",pid,entry,sl,tp,err)){
      gset("init_handled",1); gset("locked",1);
      Notify("signal_result",id+"|REJECTED:"+err);
      Notify("DAY_LOCKED","initial order failed ("+err+") - no further trades today");
      return;
   }
   gset("init_pid",(double)pid); gset("init_sl",sl); gset("init_tp",tp);
   DrawTradeArrow("INIT_OPEN_"+(string)pid,TimeCurrent(),entry,clrDodgerBlue,"INIT",(isBuy?233:234),!isBuy,false);
   int digits=(int)SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS);
   Notify("signal_result",id+"|OPENED:"+(string)pid);
   Notify("trade_opened","INITIAL|"+dir+"|"+InpSymbol+"|"+DoubleToString(s_ilot,2)
      +"|"+DoubleToString(entry,digits)+"|"+DoubleToString(sl,digits)+"|"+DoubleToString(tp,digits)+"|"+(string)pid);
}

//---------------- restart reconciliation ----------------
void Reconcile(){
   CheckRollover();
   if(gget("init_used")==1 && gget("init_handled")==0){
      ulong pid=(ulong)gget("init_pid");
      if(pid==0){   // crashed between persist and order result
         for(int i=PositionsTotal()-1;i>=0;i--){ ulong t=PositionGetTicket(i); if(t==0) continue;
            if(PositionGetString(POSITION_SYMBOL)==InpSymbol && PositionGetInteger(POSITION_MAGIC)==InpMagic){
               pid=(ulong)PositionGetInteger(POSITION_IDENTIFIER); gset("init_pid",(double)pid); } }
         if(pid==0){ gset("init_handled",1); gset("locked",1); Notify("DAY_LOCKED","restart: initial order state unknown - locked for safety"); }
      }
      if(pid!=0 && !IsPidOpen(pid) && HistorySelectByPosition(pid)){
         for(int i=HistoryDealsTotal()-1;i>=0;i--){ ulong d=HistoryDealGetTicket(i);
            if(HistoryDealGetInteger(d,DEAL_ENTRY)==DEAL_ENTRY_OUT){
               long rsn=HistoryDealGetInteger(d,DEAL_REASON);
               ReportExitDeal(d);
               ProcessClose(pid,rsn,true);
               break;
            }
         }
      }
   }
   if(gget("rec_used")==1 && gget("rec_handled")==0){
      ulong pid=(ulong)gget("rec_pid");
      if(pid==0 || (!IsPidOpen(pid) && HistorySelectByPosition(pid))){
         gset("rec_handled",1);
         if((int)MathMax(gget("init_count"),gget("init_used"))>=s_max_trades) gset("complete",1);
         Notify("RECOVERY_CLOSED","restart: recovery position found closed/unknown");
      }
   }
}

//---------------- settings persistence ----------------
void SaveSettings(){
   gset("s_ilot",s_ilot); gset("s_rlot",s_rlot); gset("s_tp",s_tp); gset("s_sl",s_sl); gset("s_rtp",s_rtp); gset("s_rsl",s_rsl);
   gset("s_stop",s_stop?1:0); gset("s_dloss",s_dloss); gset("s_dprof",s_dprof); gset("s_pclose",s_pclose?1:0); gset("s_maxlot",s_maxlot); gset("s_max_trades",s_max_trades);
   gset("s_wstart",s_wstart); gset("s_wend",s_wend); gset("s_maxspread",s_maxspread);
}
void LoadSettings(){
   s_ilot=gget("s_ilot"); s_rlot=gget("s_rlot");
   if(gget("s_tp")>0){s_tp=gget("s_tp"); s_sl=gget("s_sl"); s_rtp=gget("s_rtp");}
   s_rsl=gget("s_rsl");
   s_stop=(gget("s_stop")==1);
   s_dloss=gget("s_dloss"); s_dprof=gget("s_dprof");
   if(GlobalVariableCheck(GV("s_pclose"))) s_pclose=(gget("s_pclose")==1);
   if(gget("s_maxlot")>0) s_maxlot=gget("s_maxlot");
   if(gget("s_max_trades")>=1) s_max_trades=(int)MathMin(20.0,MathMax(1.0,gget("s_max_trades")));
   if(GlobalVariableCheck(GV("s_wstart"))) s_wstart=(int)gget("s_wstart");
   if(GlobalVariableCheck(GV("s_wend"))) s_wend=(int)gget("s_wend");
   if(GlobalVariableCheck(GV("s_maxspread"))) s_maxspread=gget("s_maxspread");
}

//---------------- lifecycle ----------------
int OnInit(){
   if(!SymbolSelect(InpSymbol,true)){ Print("Symbol not found: ",InpSymbol); return INIT_FAILED; }
   ChartSetInteger(0,CHART_SHOW_TRADE_HISTORY,false);
   ChartSetInteger(0,CHART_SHOW_TRADE_LEVELS,true);
   s_synced_history=false;
   s_tf=TfToStr((ENUM_TIMEFRAMES)Period());
   s_wstart=InpStartMinIST; s_wend=InpEndMinIST; s_maxspread=InpMaxSpreadPts;
   LoadSettings();
   Reconcile();
   DrawRecentHistoryArrows();
   EventSetTimer(InpPollSeconds);
   Print("SPX500 bridge EA v2.39 started. Bot=",InpBotId," Magic=",InpMagic," Symbol=",InpSymbol," TF=",s_tf," tick=",SymbolInfoDouble(InpSymbol,SYMBOL_TRADE_TICK_SIZE)," digits=",SymbolInfoInteger(InpSymbol,SYMBOL_DIGITS)," PointSize=",InpPointSize);
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason){ EventKillTimer(); }
void OnTick(){}

void OnTimer(){
   CheckRollover();
   double flt=ManagedFloating();
   if(InpMaxLossMoney>0 && CountManaged()>0 && flt<=-InpMaxLossMoney){
      gset("locked",1); gset("init_handled",1); gset("rec_handled",1); CloseAllManaged();
      Notify("EMERGENCY_CUTOFF","floating loss reached "+DoubleToString(-InpMaxLossMoney,2)+" - positions closed, day locked");
   }
   if(s_dloss>0 && CountManaged()>0 && (s_today_pl+flt)<=-s_dloss){
      gset("locked",1); gset("init_handled",1); gset("rec_handled",1); CloseAllManaged();
      Notify("DAILY_LOSS_CUTOFF","live day P/L "+DoubleToString(s_today_pl+flt,2)+" hit limit -"+DoubleToString(s_dloss,2)+" - positions closed, day locked");
   }
   if(s_dprof>0 && s_pclose && CountManaged()>0 && (s_today_pl+flt)>=s_dprof){
      gset("complete",1); gset("locked",1); gset("init_handled",1); gset("rec_handled",1); CloseAllManaged();
      Notify("DAILY_PROFIT_CUTOFF","live day P/L "+DoubleToString(s_today_pl+flt,2)+" hit target +"+DoubleToString(s_dprof,2)+" - positions closed, day complete");
   }
   string body=Http("POST","/poll",PollPayload());
   if(body=="") return;                      // server down: broker-side TP/SL keep working; recovery still driven locally
   if(!s_synced_history){ s_synced_history=true; SyncRecentClosedDeals(); }
   s_auto=(GetVal(body,"auto")=="1");
   s_stop=(GetVal(body,"stop")=="1");
   s_ilot=StringToDouble(GetVal(body,"initial_lot")); s_rlot=StringToDouble(GetVal(body,"recovery_lot"));
   double tp=StringToDouble(GetVal(body,"tp")), sl=StringToDouble(GetVal(body,"sl")), rtp=StringToDouble(GetVal(body,"rtp"));
   if(tp>0 && sl>0 && rtp>0){ s_tp=tp; s_sl=sl; s_rtp=rtp; }
   string rslStr=GetVal(body,"rsl"); if(rslStr!="") s_rsl=MathMax(0.0,StringToDouble(rslStr));
   string wsStr=GetVal(body,"win_start"); if(wsStr!="") s_wstart=(int)StringToInteger(wsStr);
   string weStr=GetVal(body,"win_end"); if(weStr!="") s_wend=(int)StringToInteger(weStr);
   string ctf=GetVal(body,"chart_tf");
   bool tfChanged=false;
   if(ctf=="M1"||ctf=="M5"||ctf=="M15"||ctf=="M30"||ctf=="H1"||ctf=="H4"||ctf=="D1"){
      ENUM_TIMEFRAMES srvTf=ParseTf(ctf);
      int lastSrvTf=(int)gget("srv_tf");
      if(lastSrvTf!=0 && lastSrvTf!=(int)srvTf && Period()!=srvTf) tfChanged=true;
      gset("srv_tf",(double)srvTf);
      s_tf=ctf;
   }
   s_dloss=StringToDouble(GetVal(body,"daily_loss_limit"));
   s_dprof=StringToDouble(GetVal(body,"daily_profit_target"));
   string pcStr=GetVal(body,"profit_close_open"); if(pcStr!="") s_pclose=(pcStr=="1");
   double ml=StringToDouble(GetVal(body,"max_lot")); if(ml>0) s_maxlot=ml;
   string msStr=GetVal(body,"max_spread"); if(msStr!="") s_maxspread=MathMax(0.0,StringToDouble(msStr));
   int mt=(int)StringToInteger(GetVal(body,"max_daily_trades")); if(mt>=1 && mt<=20) s_max_trades=mt;
   s_today_pl=StringToDouble(GetVal(body,"today_pl"));
   SaveSettings();
   if(GetVal(body,"close_all")=="1"){
      gset("locked",1); gset("init_handled",1); gset("rec_handled",1); CloseAllManaged();
      Notify("close_all_done","manual close-all executed, day locked");
   }
   string cmdId=GetVal(body,"cmd_id");
   if(cmdId!="") ExecuteCommand(cmdId,GetVal(body,"cmd_action"),GetVal(body,"cmd_ticket"),GetVal(body,"cmd_sl"),GetVal(body,"cmd_tp"));
   string sid=GetVal(body,"sig_id"), dir=GetVal(body,"sig_dir");
   if(sid!="" && (dir=="BUY"||dir=="SELL")) HandleSignal(sid,dir);
   if(tfChanged) ChartSetSymbolPeriod(0,InpSymbol,ParseTf(s_tf));
}
//+------------------------------------------------------------------+
