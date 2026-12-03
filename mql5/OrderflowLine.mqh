//+------------------------------------------------------------------+
//| OrderflowLine.mqh                                                 |
//| One text line: is the futures volume of the current 5 / 15 min    |
//| bar pushing with the move or against it?                          |
//| Data: OrderflowDOM (Python) writes Common\Files\OrderflowDOM\     |
//| <feed>.txt; this module only READS it (K lines = bar delta).      |
//| It also writes chart_<feed>.txt (feed, timeframe) so the DOM      |
//| window of that market follows this chart.                         |
//| Display only: no trading functions, nothing feeds the lot size.   |
//| Optional module for your own EA or panel (include and call it).  |
//| 2026-12-02 v1.00. Information, not a signal (untested, see        |
//| docs/RESEARCH.md: bar delta did not sort breakout trades).         |
//+------------------------------------------------------------------+
#property strict

class COrderflowLine
{
private:
   bool     m_on;
   string   m_feed;
   string   m_status;
   long     m_writtenMs;
   bool     m_haveFile;
   // [0] = bar before, [1] = running bar (as far as present), 300 s and 900 s bars
   int      m_n5, m_n15;
   double   m_open5[2], m_close5[2], m_open15[2], m_close15[2];
   long     m_delta5[2], m_vol5[2], m_delta15[2], m_vol15[2];

   static string FeedOf(const string symbol)
   {
      string s = symbol;
      StringToUpper(s);
      if(StringFind(s, "US100") >= 0 || StringFind(s, "NAS") >= 0 || StringFind(s, "USTEC") >= 0 || StringFind(s, "NDX") >= 0)
         return "NQ";
      if(StringFind(s, "US30") >= 0 || StringFind(s, "WS30") >= 0 || StringFind(s, "DJ") >= 0 || StringFind(s, "DOW") >= 0)
         return "YM";
      if(StringFind(s, "GER40") >= 0 || StringFind(s, "DE40") >= 0 || StringFind(s, "DAX") >= 0 || StringFind(s, "GER30") >= 0)
         return "FDAX";
      return "";
   }

   static string Signed(const long v) { return (v > 0 ? "+" : "") + IntegerToString(v); }

public:
   COrderflowLine() : m_on(false), m_feed(""), m_status(""), m_writtenMs(0), m_haveFile(false), m_n5(0), m_n15(0) {}

   // feed "" = pick it from the chart symbol; markets without a feed stay silent
   void Setup(const bool on, const string feed)
   {
      m_feed = (feed != "") ? feed : FeedOf(_Symbol);
      m_on = on && m_feed != "";
      Tell();
   }

   bool Active() const { return m_on; }

   // tell the DOM window which timeframe this chart shows (called on init and on a chart click)
   void Tell()
   {
      if(!m_on) return;
      int h = FileOpen("OrderflowDOM\\chart_" + m_feed + ".txt", FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ);
      if(h == INVALID_HANDLE) return;
      FileWriteString(h, m_feed + "," + IntegerToString(PeriodSeconds()) + "," + IntegerToString((long)TimeGMT()) + "," + _Symbol + "\n");
      FileClose(h);
   }

   void Read()
   {
      if(!m_on) return;
      m_n5 = 0; m_n15 = 0;
      int h = FileOpen("OrderflowDOM\\" + m_feed + ".txt", FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ | FILE_SHARE_WRITE);
      if(h == INVALID_HANDLE) { m_haveFile = false; return; }
      m_haveFile = true;
      while(!FileIsEnding(h))
      {
         string line = FileReadString(h);
         string f[];
         int n = StringSplit(line, ',', f);
         if(n >= 6 && f[0] == "H")
         {
            m_status = f[4];
            m_writtenMs = StringToInteger(f[5]);
         }
         else if(n >= 8 && f[0] == "K")
         {
            long sec = StringToInteger(f[1]);
            if(sec == 300 && m_n5 < 2)
            {
               m_open5[m_n5] = StringToDouble(f[4]); m_close5[m_n5] = StringToDouble(f[5]);
               m_delta5[m_n5] = StringToInteger(f[6]); m_vol5[m_n5] = StringToInteger(f[7]); m_n5++;
            }
            else if(sec == 900 && m_n15 < 2)
            {
               m_open15[m_n15] = StringToDouble(f[4]); m_close15[m_n15] = StringToDouble(f[5]);
               m_delta15[m_n15] = StringToInteger(f[6]); m_vol15[m_n15] = StringToInteger(f[7]); m_n15++;
            }
         }
      }
      FileClose(h);
   }

   // state: 1 = volume with the move, -1 = against it, 0 = no clear answer / no data
   // false = show nothing (module off, no feed for this symbol, or the DOM app never ran)
   bool Line(string &head, string &val, string &verdict, string &before, int &state, string &tip)
   {
      state = 0; val = ""; verdict = ""; before = "";
      if(!m_on || !m_haveFile) return false;
      bool use5 = (PeriodSeconds() <= 300);
      head = "Flow " + (use5 ? "5m" : "15m");
      tip = "Futures order flow of " + m_feed + " (OrderflowDOM): delta = contracts bought at the ask minus sold at the bid "
            "in the current " + (use5 ? "5" : "15") + " min bar. WITH = the bar moves in the direction of the net volume, "
            "AGAINST = it moves the other way. Information, not a signal (untested).";
      long age = (long)TimeGMT() - m_writtenMs / 1000;
      if(m_writtenMs <= 0 || age > 5)
      {
         val = "no data (DOM app not running)";
         return true;
      }
      int n = use5 ? m_n5 : m_n15;
      if(n == 0)
      {
         val = "no bar yet";
         return true;
      }
      int cur = n - 1;
      double open = use5 ? m_open5[cur] : m_open15[cur], close = use5 ? m_close5[cur] : m_close15[cur];
      long delta = use5 ? m_delta5[cur] : m_delta15[cur], vol = use5 ? m_vol5[cur] : m_vol15[cur];
      val = "delta " + Signed(delta) + " of " + IntegerToString(vol);
      double move = close - open;
      if(move != 0 && delta != 0)
      {
         bool with = (move > 0) == (delta > 0);
         state = with ? 1 : -1;
         verdict = (with ? "WITH the " : "AGAINST the ") + (move > 0 ? "up move" : "down move");
      }
      else
         verdict = "flat";
      if(n > 1)
      {
         double pm = (use5 ? m_close5[0] : m_close15[0]) - (use5 ? m_open5[0] : m_open15[0]);
         long pd = use5 ? m_delta5[0] : m_delta15[0];
         before = "before " + Signed(pd) + ((pm != 0 && pd != 0) ? (((pm > 0) == (pd > 0)) ? " with" : " against") : "");
      }
      if(m_status != "LIVE")
         before += (before == "" ? "" : "  ") + "(" + m_status + ")";      // replay / simulator data is not today's market
      return true;
   }
};
//+------------------------------------------------------------------+
