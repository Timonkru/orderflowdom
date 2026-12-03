//+------------------------------------------------------------------+
//| OrderflowDOM.mq5                                                  |
//| Shows real exchange order flow (futures) on a CFD chart.          |
//| Data comes from the OrderflowDOM Python app via a text file in    |
//| Terminal\Common\Files\OrderflowDOM\<feed>.txt (see bridge.py).    |
//| Futures prices are shifted to the CFD with a running basis        |
//| (CFD mid - future mid, smoothed). Text only: never covers candles.|
//| Read-only: no trading functions at all.                           |
//+------------------------------------------------------------------+
#property copyright "OrderflowDOM"
#property version   "1.31"
#property strict
#property indicator_chart_window
#property indicator_plots 0

input string          InpFeed          = "NQ";        // Feed name (NQ, YM, FDAX, ...)
input int             InpTimerMs       = 200;         // Refresh interval (ms)
input int             InpStaleSec      = 5;           // File older than this = stale
input bool            InpShowStats     = true;        // Two status lines (CVD, delta, basis)
input bool            InpShowBarDelta  = true;        // Third line: delta of the current bar (5 or 15 min) with or against the move
input bool            InpTellWindow    = true;        // Tell the DOM window which chart is active (market + timeframe)
input ENUM_BASE_CORNER InpCorner       = CORNER_LEFT_UPPER; // Corner for status lines
input int             InpX             = 10;          // Status lines X offset
input int             InpY             = 120;         // Status lines Y offset (below one-click panel)
input bool            InpShowWalls     = true;        // Large resting orders at right edge
input bool            InpShowProfile   = true;        // POC / VAH / VAL at right edge
input bool            InpShowPrints    = false;       // Big prints as numbers at their bar (can touch wicks)
input bool            InpShowIce       = true;        // Iceberg fills (hidden size) at right edge
input bool            InpAlertIce      = false;       // Terminal alert on a new iceberg fill
input bool            InpAlertBigPrint = false;       // Terminal alert on a new big print
input bool            InpLogCfd        = true;        // Log CFD quote + future quote once per second (research)
input double          InpBasisAlpha    = 0.05;        // Basis smoothing (0..1, per refresh)
input bool            InpManualBasis   = false;       // Use fixed basis instead of measured one
input double          InpBasisValue    = 0.0;         // Fixed basis (CFD - future), if manual
input int             InpFontSize      = 8;           // Font size
input color           InpTextColor     = clrSilver;   // Neutral text
input color           InpBidColor      = clrMediumSeaGreen; // Bid / buy color
input color           InpAskColor      = clrIndianRed;      // Ask / sell color
input color           InpLevelColor    = clrGoldenrod;      // POC / VA color
input color           InpIceColor      = clrDeepSkyBlue;    // Iceberg color

string   g_prefix;
string   g_file;
string   g_gvBasis;
double   g_basis      = 0.0;
bool     g_haveBasis  = false;
bool     g_liveSeen   = false;

// parsed snapshot
string   g_status     = "NO FILE";
long     g_eventMs    = 0;
long     g_writtenMs  = 0;
double   g_last=0, g_bid=0, g_ask=0;
long     g_cvd=0, g_d1=0, g_d5=0, g_vol=0;
double   g_poc=0, g_vah=0, g_val=0;
bool     g_haveProfile=false;
string   g_wSide[];  double g_wPrice[]; long g_wSize[];
long     g_pMs[];    double g_pPrice[]; long g_pSize[]; string g_pSide[];
long     g_iMs[];    string g_iSide[];  double g_iPrice[]; long g_iHidden[];
double   g_bidSize=0, g_askSize=0;
// K lines: [0] = bar before, [1] = running bar, for 300 s and 900 s bars
long     g_kStart5[2], g_kDelta5[2], g_kVol5[2];   double g_kOpen5[2], g_kClose5[2];   int g_kN5 = 0;
long     g_kStart15[2], g_kDelta15[2], g_kVol15[2]; double g_kOpen15[2], g_kClose15[2]; int g_kN15 = 0;
long     g_lagMs      = -1;
long     g_alertIceMs = 0, g_alertPrintMs = 0;
bool     g_alertArmed = false;
int      g_logHandle  = INVALID_HANDLE;
string   g_logDay     = "";
datetime g_logLast    = 0;

//+------------------------------------------------------------------+
int OnInit()
{
   g_prefix  = "OFD_" + InpFeed + "_";
   g_file    = "OrderflowDOM\\" + InpFeed + ".txt";
   g_gvBasis = "OFD_basis_" + InpFeed + "_" + _Symbol;
   if(GlobalVariableCheck(g_gvBasis))
   {
      g_basis = GlobalVariableGet(g_gvBasis);
      g_haveBasis = true;
   }
   IndicatorSetString(INDICATOR_SHORTNAME, "OrderflowDOM " + InpFeed);
   TellWindow();
   EventSetMillisecondTimer(MathMax(100, InpTimerMs));
   return(INIT_SUCCEEDED);
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   if(g_logHandle != INVALID_HANDLE)
   {
      FileClose(g_logHandle);
      g_logHandle = INVALID_HANDLE;
   }
   ObjectsDeleteAll(0, g_prefix);
   ChartRedraw();
}

int OnCalculate(const int rates_total, const int prev_calculated, const int begin, const double &price[])
{
   return(rates_total);
}

void OnTimer()
{
   ReadFile();
   UpdateBasis();
   CheckAlerts();
   LogCfd();
   Draw();
}

void OnChartEvent(const int id, const long &lparam, const double &dparam, const string &sparam)
{
   if(id == CHARTEVENT_CHART_CHANGE)
      Draw();
   if(id == CHARTEVENT_CLICK)
      TellWindow();      // the chart clicked last is the one the DOM window follows
}

//+------------------------------------------------------------------+
//| Tell the DOM window which chart is active                         |
//| File: Common\\Files\\OrderflowDOM\\chart_<feed>.txt                 |
//| <feed>,<period_seconds>,<gmt_seconds>,<symbol>                    |
//+------------------------------------------------------------------+
void TellWindow()
{
   if(!InpTellWindow)
      return;
   int h = FileOpen("OrderflowDOM\\chart_" + InpFeed + ".txt", FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ);
   if(h == INVALID_HANDLE)
      return;
   FileWriteString(h, InpFeed + "," + IntegerToString(PeriodSeconds()) + "," +
                      IntegerToString((long)TimeGMT()) + "," + _Symbol + "\n");
   FileClose(h);
}

//+------------------------------------------------------------------+
//| File parsing                                                      |
//+------------------------------------------------------------------+
bool ReadFile()
{
   ResetLastError();
   int h = FileOpen(g_file, FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE)
   {
      g_status = "NO FILE";
      return(false);
   }
   ArrayResize(g_wSide, 0); ArrayResize(g_wPrice, 0); ArrayResize(g_wSize, 0);
   ArrayResize(g_pMs, 0);   ArrayResize(g_pPrice, 0); ArrayResize(g_pSize, 0); ArrayResize(g_pSide, 0);
   ArrayResize(g_iMs, 0);   ArrayResize(g_iSide, 0);  ArrayResize(g_iPrice, 0); ArrayResize(g_iHidden, 0);
   g_haveProfile = false;
   g_bid = 0; g_ask = 0; g_last = 0; g_bidSize = 0; g_askSize = 0;
   g_lagMs = -1;
   g_kN5 = 0; g_kN15 = 0;
   while(!FileIsEnding(h))
   {
      string line = FileReadString(h);
      if(StringLen(line) < 2)
         continue;
      string f[];
      int n = StringSplit(line, ',', f);
      if(n < 1)
         continue;
      if(f[0] == "H" && n >= 6)
      {
         g_eventMs   = StringToInteger(f[3]);
         g_status    = f[4];
         g_writtenMs = StringToInteger(f[5]);
      }
      else if(f[0] == "Q" && n >= 6)
      {
         g_last = StringToDouble(f[1]);
         g_bid  = StringToDouble(f[2]);
         g_ask  = StringToDouble(f[3]);
         g_bidSize = StringToDouble(f[4]);
         g_askSize = StringToDouble(f[5]);
      }
      else if(f[0] == "T" && n >= 2)
         g_lagMs = StringToInteger(f[1]);
      else if(f[0] == "K" && n >= 8)
      {
         long sec = StringToInteger(f[1]);
         if(sec == 300 && g_kN5 < 2)
         {
            g_kStart5[g_kN5] = StringToInteger(f[2]); g_kOpen5[g_kN5] = StringToDouble(f[4]);
            g_kClose5[g_kN5] = StringToDouble(f[5]);  g_kDelta5[g_kN5] = StringToInteger(f[6]);
            g_kVol5[g_kN5]   = StringToInteger(f[7]); g_kN5++;
         }
         else if(sec == 900 && g_kN15 < 2)
         {
            g_kStart15[g_kN15] = StringToInteger(f[2]); g_kOpen15[g_kN15] = StringToDouble(f[4]);
            g_kClose15[g_kN15] = StringToDouble(f[5]);  g_kDelta15[g_kN15] = StringToInteger(f[6]);
            g_kVol15[g_kN15]   = StringToInteger(f[7]); g_kN15++;
         }
      }
      else if(f[0] == "D" && n >= 5)
      {
         g_cvd = StringToInteger(f[1]);
         g_d1  = StringToInteger(f[2]);
         g_d5  = StringToInteger(f[3]);
         g_vol = StringToInteger(f[4]);
      }
      else if(f[0] == "L" && n >= 4)
      {
         g_poc = StringToDouble(f[1]);
         g_vah = StringToDouble(f[2]);
         g_val = StringToDouble(f[3]);
         g_haveProfile = true;
      }
      else if(f[0] == "W" && n >= 4)
      {
         int k = ArraySize(g_wSide);
         ArrayResize(g_wSide, k + 1); ArrayResize(g_wPrice, k + 1); ArrayResize(g_wSize, k + 1);
         g_wSide[k]  = f[1];
         g_wPrice[k] = StringToDouble(f[2]);
         g_wSize[k]  = StringToInteger(f[3]);
      }
      else if(f[0] == "P" && n >= 5)
      {
         int k = ArraySize(g_pMs);
         ArrayResize(g_pMs, k + 1); ArrayResize(g_pPrice, k + 1); ArrayResize(g_pSize, k + 1); ArrayResize(g_pSide, k + 1);
         g_pMs[k]    = StringToInteger(f[1]);
         g_pPrice[k] = StringToDouble(f[2]);
         g_pSize[k]  = StringToInteger(f[3]);
         g_pSide[k]  = f[4];
      }
      else if(f[0] == "I" && n >= 6)
      {
         int k = ArraySize(g_iMs);
         ArrayResize(g_iMs, k + 1); ArrayResize(g_iSide, k + 1); ArrayResize(g_iPrice, k + 1); ArrayResize(g_iHidden, k + 1);
         g_iMs[k]     = StringToInteger(f[1]);
         g_iSide[k]   = f[2];
         g_iPrice[k]  = StringToDouble(f[3]);
         g_iHidden[k] = StringToInteger(f[4]);
      }
   }
   FileClose(h);
   return(true);
}

long AgeSec()
{
   if(g_writtenMs <= 0)
      return(999999);
   return((long)TimeGMT() - g_writtenMs / 1000);
}

bool IsFresh()
{
   return(g_status != "NO FILE" && AgeSec() <= InpStaleSec);
}

//+------------------------------------------------------------------+
//| Basis: CFD mid minus future mid, exponentially smoothed           |
//+------------------------------------------------------------------+
void UpdateBasis()
{
   if(InpManualBasis)
   {
      g_basis = InpBasisValue;
      g_haveBasis = true;
      return;
   }
   if(!IsFresh() || g_bid <= 0 || g_ask <= 0 || g_ask < g_bid)
      return;
   if(g_status != "LIVE" && g_status != "SIM" && g_status != "REPLAY")
      return;
   MqlTick t;
   if(!SymbolInfoTick(_Symbol, t) || t.bid <= 0 || t.ask <= 0)
      return;
   double sample = (t.bid + t.ask) / 2.0 - (g_bid + g_ask) / 2.0;
   if(g_status != "LIVE")
   {
      // simulator / replay prices are not today's market: pin the levels to the
      // current CFD price for display and never store this basis
      g_basis = sample;
      g_haveBasis = true;
      return;
   }
   if(!g_haveBasis || !g_liveSeen)
      g_basis = sample;      // first live sample of this run: do not trust an older stored value
   else
      g_basis += MathMax(0.0, MathMin(1.0, InpBasisAlpha)) * (sample - g_basis);
   g_haveBasis = true;
   g_liveSeen = true;
   GlobalVariableSet(g_gvBasis, g_basis);
}

double ToCfd(double futPrice)
{
   return(futPrice + (g_haveBasis ? g_basis : 0.0));
}

//+------------------------------------------------------------------+
//| Alerts (optional) and research log                                |
//+------------------------------------------------------------------+
void CheckAlerts()
{
   long lastIce = 0, lastPrint = 0;
   int nI = ArraySize(g_iMs), nP = ArraySize(g_pMs);
   if(nI > 0) lastIce = g_iMs[nI - 1];
   if(nP > 0) lastPrint = g_pMs[nP - 1];
   if(!g_alertArmed)
   {
      // first read after attach: remember what is already there, alert only on new events
      if(g_status == "NO FILE")
         return;
      g_alertIceMs = lastIce;
      g_alertPrintMs = lastPrint;
      g_alertArmed = true;
      return;
   }
   if(!IsFresh())
      return;
   if(lastIce > g_alertIceMs)
   {
      g_alertIceMs = lastIce;
      if(InpAlertIce)
         Alert(InpFeed, " ICE ", (g_iSide[nI - 1] == "B" ? "bid " : "ask "),
               DoubleToString(ToCfd(g_iPrice[nI - 1]), _Digits), " +", IntegerToString(g_iHidden[nI - 1]));
   }
   if(lastPrint > g_alertPrintMs)
   {
      g_alertPrintMs = lastPrint;
      if(InpAlertBigPrint)
         Alert(InpFeed, " big print ", IntegerToString(g_pSize[nP - 1]), (g_pSide[nP - 1] == "B" ? " buy @" : " sell @"),
               DoubleToString(ToCfd(g_pPrice[nP - 1]), _Digits));
   }
}

// One row per second: CFD quote next to the future quote of the same moment.
// File: Common\Files\OrderflowDOM\cfdlog\<feed>_<symbol>_<yyyymmdd>.csv (GMT day)
// gmt, tick_msc(server), cfd_bid, cfd_ask, fut_bid, fut_ask, fut_bid_size, fut_ask_size, basis, event_ms, written_ms, status
void LogCfd()
{
   if(!InpLogCfd || g_status != "LIVE" || !IsFresh() || g_bid <= 0 || g_ask <= 0)
      return;
   datetime now = TimeGMT();
   if(now == g_logLast)
      return;
   MqlTick t;
   if(!SymbolInfoTick(_Symbol, t) || t.bid <= 0 || t.ask <= 0)
      return;
   g_logLast = now;
   string day = TimeToString(now, TIME_DATE);
   StringReplace(day, ".", "");
   if(day != g_logDay || g_logHandle == INVALID_HANDLE)
   {
      if(g_logHandle != INVALID_HANDLE)
         FileClose(g_logHandle);
      string name = "OrderflowDOM\\cfdlog\\" + InpFeed + "_" + _Symbol + "_" + day + ".csv";
      g_logHandle = FileOpen(name, FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ);
      g_logDay = day;
      if(g_logHandle == INVALID_HANDLE)
         return;
      FileSeek(g_logHandle, 0, SEEK_END);
   }
   FileWriteString(g_logHandle,
      IntegerToString((long)now) + "," + IntegerToString(t.time_msc) + "," +
      DoubleToString(t.bid, _Digits) + "," + DoubleToString(t.ask, _Digits) + "," +
      DoubleToString(g_bid, 2) + "," + DoubleToString(g_ask, 2) + "," +
      DoubleToString(g_bidSize, 0) + "," + DoubleToString(g_askSize, 0) + "," +
      DoubleToString(g_basis, 2) + "," + IntegerToString(g_eventMs) + "," + IntegerToString(g_writtenMs) + "," +
      g_status + "\n");
   FileFlush(g_logHandle);
}

//+------------------------------------------------------------------+
//| Drawing (labels only, no filled objects)                          |
//+------------------------------------------------------------------+
// broker server time minus GMT, rounded to 15 min (prints carry UTC ms)
long ServerOffset()
{
   long off = (long)(TimeTradeServer() - TimeGMT());
   return((long)MathRound(off / 900.0) * 900);
}

string Signed(long v)
{
   return((v > 0 ? "+" : "") + IntegerToString(v));
}

// One bar in words: is the traded volume pushing in the direction the bar moves, or against it?
// state: 1 = delta with the move, -1 = against it, 0 = no clear answer
string BarWords(double open, double close, long delta, long vol, int &state)
{
   double move = close - open;
   state = 0;
   string dir = move > 0 ? "up" : (move < 0 ? "down" : "flat");
   string txt = "delta " + Signed(delta) + " of " + IntegerToString(vol) + ", bar " + dir;
   if(move == 0 || delta == 0 || vol <= 0)
      return(txt);
   bool with = (move > 0) == (delta > 0);
   state = with ? 1 : -1;
   return(txt + (with ? " -> volume WITH the move" : " -> volume AGAINST the move"));
}

void Label(string name, int x, int y, string text, color clr, ENUM_BASE_CORNER corner, ENUM_ANCHOR_POINT anchor)
{
   string obj = g_prefix + name;
   if(ObjectFind(0, obj) < 0)
   {
      ObjectCreate(0, obj, OBJ_LABEL, 0, 0, 0);
      ObjectSetInteger(0, obj, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, obj, OBJPROP_HIDDEN, true);
      ObjectSetInteger(0, obj, OBJPROP_BACK, false);
      ObjectSetString(0, obj, OBJPROP_FONT, "Consolas");
   }
   ObjectSetInteger(0, obj, OBJPROP_CORNER, corner);
   ObjectSetInteger(0, obj, OBJPROP_ANCHOR, anchor);
   ObjectSetInteger(0, obj, OBJPROP_XDISTANCE, x);
   ObjectSetInteger(0, obj, OBJPROP_YDISTANCE, y);
   ObjectSetInteger(0, obj, OBJPROP_FONTSIZE, InpFontSize);
   ObjectSetInteger(0, obj, OBJPROP_COLOR, clr);
   ObjectSetString(0, obj, OBJPROP_TEXT, text);
}

void PriceTag(string name, double cfdPrice, string text, color clr)
{
   int x, y;
   if(!ChartTimePriceToXY(0, 0, TimeCurrent(), cfdPrice, x, y))
      return;
   int h = (int)ChartGetInteger(0, CHART_HEIGHT_IN_PIXELS);
   if(y < 0 || y > h)
   {
      ObjectDelete(0, g_prefix + name);
      return;
   }
   int w = (int)ChartGetInteger(0, CHART_WIDTH_IN_PIXELS);
   Label(name, w - 4, y, text, clr, CORNER_LEFT_UPPER, ANCHOR_RIGHT);
}

void DeleteByPrefix(string sub)
{
   ObjectsDeleteAll(0, g_prefix + sub);
}

void Draw()
{
   bool fresh = IsFresh();
   int lineH = InpFontSize + 7;
   ENUM_ANCHOR_POINT anc = (InpCorner == CORNER_LEFT_UPPER) ? ANCHOR_LEFT_UPPER :
                           (InpCorner == CORNER_RIGHT_UPPER) ? ANCHOR_RIGHT_UPPER :
                           (InpCorner == CORNER_LEFT_LOWER) ? ANCHOR_LEFT_LOWER : ANCHOR_RIGHT_LOWER;
   bool down = (InpCorner == CORNER_LEFT_LOWER || InpCorner == CORNER_RIGHT_LOWER);

   if(InpShowStats)
   {
      string st = fresh ? g_status : (g_status == "NO FILE" ? "NO FILE" : "STALE " + IntegerToString(AgeSec()) + "s");
      string basis = g_haveBasis ? DoubleToString(g_basis, _Digits > 2 ? 2 : _Digits) : "n/a";
      string warn = "";
      if(g_haveBasis && g_bid > 0 && MathAbs(g_basis) > 0.05 * g_bid)
         warn = "  CHECK FEED/SYMBOL";
      if(g_status == "REPLAY" || g_status == "SIM")
         warn = "  NOT LIVE: levels pinned to current price";
      string lag = (g_lagMs >= 0) ? "   lag " + IntegerToString(g_lagMs) + "ms" : "";
      string l1 = InpFeed + " " + st + lag + "   basis " + basis + "   vol " + IntegerToString(g_vol) + warn;
      string l2 = "CVD " + Signed(g_cvd) + "   d1m " + Signed(g_d1) + "   d5m " + Signed(g_d5);
      int nP = ArraySize(g_pMs);
      if(nP > 0)
      {
         int k = nP - 1;
         l2 += "   big " + IntegerToString(g_pSize[k]) + g_pSide[k] + " @" +
               DoubleToString(ToCfd(g_pPrice[k]), _Digits) + " " +
               TimeToString((datetime)(g_pMs[k] / 1000 + ServerOffset()), TIME_MINUTES);
      }
      int nI = ArraySize(g_iMs);
      if(InpShowIce && nI > 0)
      {
         int k = nI - 1;
         l1 += "   ICE " + (g_iSide[k] == "B" ? "bid " : "ask ") +
               DoubleToString(ToCfd(g_iPrice[k]), _Digits) + " +" + IntegerToString(g_iHidden[k]) + " " +
               TimeToString((datetime)(g_iMs[k] / 1000 + ServerOffset()), TIME_MINUTES);
      }
      color c1 = fresh ? InpTextColor : clrGray;
      color c2 = !fresh ? clrGray : (g_cvd >= 0 ? InpBidColor : InpAskColor);
      // third line: bar delta for this chart's timeframe (5 min bars up to M5, 15 min bars above)
      string l3 = "";
      color  c3 = clrGray;
      if(InpShowBarDelta)
      {
         bool use5 = (PeriodSeconds() <= 300);
         int  kn   = use5 ? g_kN5 : g_kN15;
         string tf = use5 ? "5m" : "15m";
         if(kn > 0)
         {
            int cur = kn - 1, st = 0, stPrev = 0;
            l3 = tf + " " + (use5 ? BarWords(g_kOpen5[cur], g_kClose5[cur], g_kDelta5[cur], g_kVol5[cur], st)
                                  : BarWords(g_kOpen15[cur], g_kClose15[cur], g_kDelta15[cur], g_kVol15[cur], st));
            if(kn > 1)
            {
               string prev = use5 ? BarWords(g_kOpen5[0], g_kClose5[0], g_kDelta5[0], g_kVol5[0], stPrev)
                                  : BarWords(g_kOpen15[0], g_kClose15[0], g_kDelta15[0], g_kVol15[0], stPrev);
               l3 += "   | before: " + Signed(use5 ? g_kDelta5[0] : g_kDelta15[0]) +
                     (stPrev > 0 ? " with" : (stPrev < 0 ? " against" : ""));
            }
            if(fresh)
               c3 = st > 0 ? InpBidColor : (st < 0 ? InpLevelColor : InpTextColor);
         }
         else
            l3 = tf + " no bar data yet";
      }
      int nLines = InpShowBarDelta ? 3 : 2;
      Label("s1", InpX, InpY + (down ? nLines - 1 : 0) * lineH, l1, c1, InpCorner, anc);
      Label("s2", InpX, InpY + (down ? nLines - 2 : 1) * lineH, l2, c2, InpCorner, anc);
      if(InpShowBarDelta)
         Label("s3", InpX, InpY + (down ? 0 : 2) * lineH, l3, c3, InpCorner, anc);
      else
         ObjectDelete(0, g_prefix + "s3");
   }
   else
      DeleteByPrefix("s");

   DeleteByPrefix("lvl_");
   DeleteByPrefix("prt_");
   if(!fresh || !g_haveBasis)
   {
      ChartRedraw();
      return;
   }

   if(InpShowProfile && g_haveProfile)
   {
      PriceTag("lvl_poc", ToCfd(g_poc), "POC -", InpLevelColor);
      PriceTag("lvl_vah", ToCfd(g_vah), "VAH -", InpLevelColor);
      PriceTag("lvl_val", ToCfd(g_val), "VAL -", InpLevelColor);
   }
   if(InpShowWalls)
   {
      for(int i = 0; i < ArraySize(g_wSide); i++)
      {
         bool bid = (g_wSide[i] == "B");
         PriceTag("lvl_w" + IntegerToString(i), ToCfd(g_wPrice[i]),
                  (bid ? "BID " : "ASK ") + IntegerToString(g_wSize[i]) + " -",
                  bid ? InpBidColor : InpAskColor);
      }
   }
   if(InpShowIce)
   {
      // sum hidden size per side and price, one tag per level
      string kSide[]; double kPrice[]; long kHidden[];
      for(int i = 0; i < ArraySize(g_iMs); i++)
      {
         int j = -1;
         for(int q = 0; q < ArraySize(kSide); q++)
            if(kSide[q] == g_iSide[i] && MathAbs(kPrice[q] - g_iPrice[i]) < 1e-9) { j = q; break; }
         if(j < 0)
         {
            j = ArraySize(kSide);
            ArrayResize(kSide, j + 1); ArrayResize(kPrice, j + 1); ArrayResize(kHidden, j + 1);
            kSide[j] = g_iSide[i]; kPrice[j] = g_iPrice[i]; kHidden[j] = 0;
         }
         kHidden[j] += g_iHidden[i];
      }
      for(int j = 0; j < ArraySize(kSide); j++)
         PriceTag("lvl_ice" + IntegerToString(j), ToCfd(kPrice[j]),
                  "ICE " + (kSide[j] == "B" ? "BID +" : "ASK +") + IntegerToString(kHidden[j]) + " -",
                  InpIceColor);
   }
   if(InpShowPrints)
   {
      long offset = ServerOffset();
      for(int i = 0; i < ArraySize(g_pMs); i++)
      {
         string obj = g_prefix + "prt_" + IntegerToString(i);
         datetime t = (datetime)(g_pMs[i] / 1000 + offset);
         ObjectCreate(0, obj, OBJ_TEXT, 0, t, ToCfd(g_pPrice[i]));
         ObjectSetInteger(0, obj, OBJPROP_SELECTABLE, false);
         ObjectSetInteger(0, obj, OBJPROP_HIDDEN, true);
         ObjectSetInteger(0, obj, OBJPROP_ANCHOR, ANCHOR_LEFT);
         ObjectSetInteger(0, obj, OBJPROP_FONTSIZE, InpFontSize);
         ObjectSetString(0, obj, OBJPROP_FONT, "Consolas");
         ObjectSetInteger(0, obj, OBJPROP_COLOR, g_pSide[i] == "B" ? InpBidColor : InpAskColor);
         ObjectSetString(0, obj, OBJPROP_TEXT, " " + IntegerToString(g_pSize[i]));
      }
   }
   ChartRedraw();
}
//+------------------------------------------------------------------+
