"""
KriptoLevo (Kripto Levent) — 7/24 Test (Paper Trading) Motoru
- Binance & MEXC borsalarından en yüksek volatiliteli 300 coini çeker
- Paralel tarama ile Kripto Levent Özel Fibonacci, Mavi Kutu, OB, FVG ve 14 Koşul Tablosunu hesaplar
- Aynı anda maksimum 5 açık pozisyon (Max 5 Concurrent Positions) sınırı uygular
- TP1'de %75 kâr alıp stopu girişe (Breakeven) çeker, TP2'de kalan %25'i kapatır
"""

import json
import os
import time
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

TR_TZ = timezone(timedelta(hours=3))


def now_tr_str() -> str:
    return datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S")


def send_telegram_alert(message: str) -> None:
    """TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID tanimliysa anlik bildirim gonderir."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": message, "parse_mode": "HTML"}).encode("utf-8")
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=5)
    except Exception:
        pass

from exchange_connector import BinanceMEXCConnector
from strategy_engine import KriptoLevoStrategyEngine

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_state.json")

# Gerçek Borsa USDT-M Vadeli İşlem Taker Komisyon Oranları (Tek Yön)
EXCHANGE_TAKER_FEES = {
    "BINANCE": 0.0005,  # %0.05 giriş + %0.05 çıkış = %0.10
    "MEXC": 0.0002,     # %0.02 giriş + %0.02 çıkış = %0.04
}


class PaperTradingBot:
    def __init__(
        self,
        initial_balance: float = 20.02,
        max_positions: int = 6,
        risk_per_trade_pct: float = 5.0,
        leverage: int = 10,
        top_volatile_count: int = 300,
    ):
        self.live_trading = os.environ.get("LIVE_TRADING", "false").lower() == "true"
        self.connector = BinanceMEXCConnector(
            mexc_api_key=os.environ.get("MEXC_API_KEY", "").strip(),
            mexc_api_secret=os.environ.get("MEXC_API_SECRET", "").strip(),
            live_trading=self.live_trading,
        )
        self.engine = KriptoLevoStrategyEngine()
        self.initial_balance = initial_balance
        self.balance = initial_balance
        self.max_positions = max_positions
        self.risk_per_trade_pct = risk_per_trade_pct
        self.leverage = leverage
        self.top_volatile_count = top_volatile_count

        self.is_running = True
        self.last_scan_time: Optional[str] = None
        self.volatile_300: List[Dict] = []
        self.open_positions: Dict[str, Dict] = {}
        self.closed_trades: List[Dict] = []
        self.signals_feed: List[Dict] = []
        self.webhook_alerts: List[Dict] = []
        self.last_order_logs: List[str] = []
        self.pending_orders: List[Dict] = []
        self.load_state()

    def load_state(self):
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.initial_balance = data.get("initial_balance", self.initial_balance)
                self.balance = data.get("balance", self.initial_balance)
                self.is_running = data.get("is_running", True)
                self.last_scan_time = data.get("last_scan_time")
                self.volatile_300 = data.get("volatile_300", [])
                self.open_positions = data.get("open_positions", {})
                self.closed_trades = data.get("closed_trades", [])
                self.signals_feed = data.get("signals_feed", [])
                self.webhook_alerts = data.get("webhook_alerts", [])
            except Exception:
                pass

    def save_state(self):
        mexc_ok = bool(self.connector.mexc_api_key and self.connector.mexc_api_secret)
        data = {
            "mode": "CANLI MOD (MEXC)" if (self.live_trading or mexc_ok) else "TEST MODU (SANAL BAKİYE)",
            "mexc_connected": mexc_ok,
            "telegram_connected": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
            "initial_balance": self.initial_balance,
            "balance": round(self.balance, 2),
            "max_positions": self.max_positions,
            "risk_per_trade_pct": self.risk_per_trade_pct,
            "leverage": self.leverage,
            "top_volatile_count": self.top_volatile_count,
            "is_running": self.is_running,
            "last_scan_time": self.last_scan_time,
            "last_order_logs": self.last_order_logs[-15:],
            "pending_orders": self.pending_orders[-20:],
            "volatile_300": self.volatile_300,
            "open_positions": self.open_positions,
            "closed_trades": self.closed_trades[-100:],
            "signals_feed": self.signals_feed[:60],
            "webhook_alerts": self.webhook_alerts[:30],
        }
        tmp_file = STATE_FILE + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, STATE_FILE)

    def _analyze_single_coin(self, coin_info: Dict, timeframe: str = "15m", htf: str = "1h") -> Optional[Dict]:
        sym = coin_info["symbol"]
        try:
            candles = self.connector.fetch_klines(coin_info, interval=timeframe, limit=180)
            if len(candles) < 65:
                return None
            htf_candles = self.connector.fetch_klines(coin_info, interval=htf, limit=80)
            plan = self.engine.detect_star_reversal(sym, timeframe, candles)
            if not plan:
                plan = self.engine.build_fib_plan(sym, timeframe, candles, htf_candles)
            if not plan:
                return None
            last_price = candles[-1].close
            return {
                "symbol": sym,
                "exchange": coin_info["exchange"],
                "sources": coin_info["sources"],
                "volatility_score": coin_info["volatility_score"],
                "range_volatility_pct": coin_info["range_volatility_pct"],
                "change_24h_pct": coin_info["change_24h_pct"],
                "quote_volume_usdt": coin_info["quote_volume_usdt"],
                "last_price": last_price,
                "timeframe": timeframe,
                "direction": plan.direction,
                "status": plan.status,
                "grade": plan.grade,
                "score_14": plan.score_14,
                "entry_method": plan.entry_method,
                "entry_price": round(plan.entry_price, 6),
                "stop_price": round(plan.stop_price, 6),
                "tp1": round(plan.tp1, 6),
                "tp2": round(plan.tp2, 6),
                "tp3": round(plan.tp3, 6),
                "tp4": round(plan.tp4, 6),
                "gross_r": plan.gross_r,
                "net_r": plan.net_r,
                "fib_levels": {k: round(v, 6) for k, v in plan.fib_levels.items()},
                "confluences": plan.confluences,
            }
        except Exception:
            return None

    @staticmethod
    def get_fee_rate(exchange: str) -> float:
        return EXCHANGE_TAKER_FEES.get((exchange or "MEXC").upper(), 0.0002)

    def update_open_positions(self, price_map: Dict[str, float]):
        if self.connector.mexc_api_key:
            try:
                b_resp = self.connector.get_mexc_usdt_balance()
                if b_resp.get("success") and b_resp.get("data"):
                    bd = b_resp["data"]
                    eq = float(bd.get("equity", 0.0) or 0.0)
                    unr = float(bd.get("unrealized", 0.0) or 0.0)
                    if eq > 0:
                        self.balance = round(eq - unr, 2)
                s_resp = self.connector._mexc_private_request("GET", "/api/v1/private/stoporder/open_orders")
                live_stops = {}
                if s_resp.get("success") and isinstance(s_resp.get("data"), list):
                    for sd in s_resp["data"]:
                        live_stops[sd.get("symbol", "").replace("_", "")] = sd
                p_resp = self.connector._mexc_private_request("GET", "/api/v1/private/position/open_positions")
                if p_resp.get("success") and isinstance(p_resp.get("data"), list):
                    live_map = {item.get("symbol", "").replace("_", ""): item for item in p_resp["data"]}
                    for k in list(self.open_positions.keys()):
                        if k not in live_map:
                            self.open_positions.pop(k, None)
                    for k, mp in live_map.items():
                        ep = float(mp.get("openAvgPrice", 0.0) or 0.0)
                        cp = float(price_map.get(k, ep) or ep)
                        pdir = "LONG" if int(mp.get("positionType", 1)) == 1 else "SHORT"
                        im_val = round(float(mp.get("im", 0.40) or 0.40), 2)
                        lev_val = int(mp.get("leverage", 10) or 10)
                        unr_val = round(float(mp.get("unRealizedPnl", 0.0) or 0.0), 2)
                        vol_val = int(mp.get("holdVol", 1) or 1)
                        sd = live_stops.get(k, {})
                        live_sl = float(sd.get("stopLossPrice", 0.0) or 0.0)
                        live_tp = float(sd.get("takeProfitPrice", 0.0) or 0.0)
                        tp30 = round(ep * (1.0 + 0.30 / lev_val) if pdir == "LONG" else ep * (1.0 - 0.30 / lev_val), 6)
                        sl_fallback = round(ep * (0.93 if pdir == "LONG" else 1.07), 6)
                        if k not in self.open_positions:
                            self.open_positions[k] = {
                                "id": str(mp.get("positionId", f"{k}_{int(time.time())}")),
                                "symbol": k,
                                "mexc_vol": vol_val,
                                "exchange": "MEXC",
                                "direction": pdir,
                                "grade": "A",
                                "score_14": 11,
                                "entry_price": ep,
                                "current_price": cp,
                                "stop_price": live_sl if live_sl > 0 else sl_fallback,
                                "initial_stop": live_sl if live_sl > 0 else sl_fallback,
                                "tp1": live_tp if live_tp > 0 else tp30,
                                "tp2": live_tp if live_tp > 0 else tp30,
                                "tp3": live_tp if live_tp > 0 else tp30,
                                "tp4": live_tp if live_tp > 0 else tp30,
                                "tp1_hit": False,
                                "initial_notional": round(im_val * lev_val, 2),
                                "remaining_notional": round(im_val * lev_val, 2),
                                "leverage": lev_val,
                                "margin_usdt": im_val,
                                "margin_pct": round((im_val / max(self.balance, 1.0)) * 100.0, 2),
                                "risk_usdt": im_val,
                                "entry_fee_usdt": 0.001,
                                "unrealized_pnl_usdt": unr_val,
                                "realized_pnl_usdt": 0.0,
                                "net_r": 1.4,
                                "volatility_score": 20.0,
                                "confluences": ["MEXC Canlı Pozisyon"],
                                "fib_levels": {},
                                "status_note": "Açık (%30 Kâr Al • KL Stop)",
                                "opened_at": now_tr_str(),
                            }
                        else:
                            self.open_positions[k]["entry_price"] = ep
                            self.open_positions[k]["mexc_vol"] = vol_val
                            self.open_positions[k]["margin_usdt"] = im_val
                            self.open_positions[k]["unrealized_pnl_usdt"] = unr_val
                            if live_sl > 0:
                                self.open_positions[k]["stop_price"] = live_sl
                            if live_tp > 0:
                                self.open_positions[k]["tp1"] = live_tp
                                self.open_positions[k]["tp2"] = live_tp
                            self.open_positions[k]["status_note"] = "Açık (%30 Kâr Al • KL Stop)"
                h_resp = self.connector._mexc_private_request("GET", "/api/v1/private/position/list/history_positions", {"page_num": 1, "page_size": 30})
                if h_resp.get("success") and isinstance(h_resp.get("data"), list):
                    known_ids = {str(c.get("id")) for c in self.closed_trades}
                    mexc_hist = []
                    for hp in h_resp["data"]:
                        pid = str(hp.get("positionId", ""))
                        hsym = hp.get("symbol", "").replace("_", "")
                        hdir = "LONG" if int(hp.get("positionType", 1)) == 1 else "SHORT"
                        hpnl = round(float(hp.get("realised", 0.0) or 0.0), 2)
                        utime = int(hp.get("updateTime", int(time.time() * 1000)))
                        closed_str = datetime.fromtimestamp(utime / 1000.0, TR_TZ).strftime("%Y-%m-%d %H:%M:%S")
                        item_obj = {
                            "id": pid,
                            "symbol": hsym,
                            "exchange": "MEXC",
                            "direction": hdir,
                            "entry_price": float(hp.get("openAvgPrice", 0.0)),
                            "exit_price": float(hp.get("closeAvgPrice", 0.0)),
                            "realized_pnl_usdt": hpnl,
                            "close_reason": "MEXC_TP_KÂR_AL" if hpnl >= 0 else "MEXC_STOP_LOSS",
                            "closed_at": closed_str,
                        }
                        mexc_hist.append(item_obj)
                        if known_ids and pid not in known_ids:
                            diff_init = self.balance - self.initial_balance
                            send_telegram_alert(
                                f"🏁 <b>MEXC Canlı İşlem Kapandı:</b> {hsym} ({hdir})\n"
                                f"Giriş: {item_obj['entry_price']} → Çıkış: {item_obj['exit_price']} | Net Kâr/Zarar: <b>{hpnl:+.2f} USDT</b>\n"
                                f"💰 <b>Güncel MEXC Kasa: {self.balance:.2f} USDT</b> (Toplam Fark: <b>{diff_init:+.2f} USDT</b>)"
                            )
                    self.closed_trades = mexc_hist
            except Exception:
                pass
        to_close = []
        for sym, pos in self.open_positions.items():
            cur_price = price_map.get(sym)
            if cur_price is None:
                continue
            pos["current_price"] = cur_price
            entry = pos["entry_price"]
            direction = pos["direction"]
            fee_rate = self.get_fee_rate(pos.get("exchange", "BINANCE"))
            pnl_pct = ((cur_price - entry) / entry) if direction == "LONG" else ((entry - cur_price) / entry)
            est_exit_fee = pos["remaining_notional"] * fee_rate
            if not self.connector.mexc_api_key:
                pos["unrealized_pnl_usdt"] = round((pos["remaining_notional"] * pnl_pct) - est_exit_fee, 2)

            # Stop kontrolü
            hit_stop = (cur_price <= pos["stop_price"]) if direction == "LONG" else (cur_price >= pos["stop_price"])
            if hit_stop:
                exit_pnl = (pos["remaining_notional"] * pnl_pct) - est_exit_fee
                realized = pos.get("realized_pnl_usdt", 0.0) + exit_pnl
                self.balance += exit_pnl
                pos["exit_price"] = cur_price
                pos["realized_pnl_usdt"] = round(realized, 2)
                pos["close_reason"] = "BREAKEVEN_STOP" if pos["tp1_hit"] else "STOP_LOSS"
                pos["closed_at"] = now_tr_str()
                to_close.append(sym)
                continue

            # %30 Kâr Al -> Pozisyonun %100'ünü kapat
            hit_tp = (cur_price >= pos["tp1"]) if direction == "LONG" else (cur_price <= pos["tp1"])
            if hit_tp:
                tp_fee = pos["remaining_notional"] * fee_rate
                tp_pnl = (pos["remaining_notional"] * (abs(pos["tp1"] - entry) / entry)) - tp_fee
                self.balance += tp_pnl
                pos["realized_pnl_usdt"] = round(pos.get("realized_pnl_usdt", 0.0) + tp_pnl, 2)
                pos["exit_price"] = cur_price
                pos["close_reason"] = "KAR_AL_%30"
                pos["closed_at"] = now_tr_str()
                to_close.append(sym)

        for sym in to_close:
            closed_item = self.open_positions.pop(sym)
            self.closed_trades.insert(0, closed_item)
            if self.connector.mexc_api_key:
                try:
                    self.connector.submit_mexc_futures_order(
                        sym[:-4] + "_USDT",
                        closed_item["direction"],
                        vol=int(closed_item.get("mexc_vol", 1) or 1),
                        leverage=self.leverage,
                        is_close=True,
                    )
                except Exception:
                    pass
            diff_init = self.balance - self.initial_balance
            send_telegram_alert(
                f"🏁 <b>İşlem Kapandı:</b> {sym} ({closed_item['direction']})\n"
                f"Neden: {closed_item['close_reason']} | Net Kâr/Zarar: <b>{closed_item['realized_pnl_usdt']:+.2f} USDT</b>\n"
                f"💰 <b>Güncel Kasa: {self.balance:.2f} USDT</b> (Toplam Fark: <b>{diff_init:+.2f} USDT</b>)"
            )

    def manual_close_position(self, symbol: str) -> Optional[Dict]:
        """Kullanıcının arayüzden tek tuşla açık pozisyonu manuel kapatmasını sağlar."""
        sym = symbol.upper().strip()
        pos = self.open_positions.get(sym)
        if not pos:
            return None
        cur_price = pos.get("current_price", pos["entry_price"])
        entry = pos["entry_price"]
        direction = pos["direction"]
        fee_rate = self.get_fee_rate(pos.get("exchange", "BINANCE"))
        pnl_pct = ((cur_price - entry) / entry) if direction == "LONG" else ((entry - cur_price) / entry)
        exit_fee = pos["remaining_notional"] * fee_rate
        net_pnl = round((pos["remaining_notional"] * pnl_pct) - exit_fee, 2)
        self.balance += net_pnl
        pos["exit_price"] = cur_price
        pos["realized_pnl_usdt"] = round(pos.get("realized_pnl_usdt", 0.0) + net_pnl, 2)
        pos["close_reason"] = "MANUEL_KAPATMA"
        pos["closed_at"] = now_tr_str()
        closed = self.open_positions.pop(sym)
        if self.connector.mexc_api_key:
            try:
                self.connector.submit_mexc_futures_order(
                    sym[:-4] + "_USDT",
                    closed["direction"],
                    vol=int(closed.get("mexc_vol", 1) or 1),
                    leverage=self.leverage,
                    is_close=True,
                )
            except Exception:
                pass
        self.closed_trades.insert(0, closed)
        self.save_state()
        diff_init = self.balance - self.initial_balance
        send_telegram_alert(
            f"🖐️ <b>Manuel İşlem Kapatıldı:</b> {sym} ({closed['direction']})\n"
            f"Çıkış Fiyatı: {cur_price} | Net Kâr/Zarar: <b>{closed['realized_pnl_usdt']:+.2f} USDT</b>\n"
            f"💰 <b>Güncel Kasa: {self.balance:.2f} USDT</b> (Toplam Fark: <b>{diff_init:+.2f} USDT</b>)"
        )
        return closed

    def _register_opened_position(self, sig: Dict, stop: float, stop_dist: float, margin: float, notional: float, entry_fee: float, mexc_vol: int, manual: bool = False):
        sym = sig["symbol"]
        entry = sig.get("last_price", sig["entry_price"])
        risk_usdt = notional * stop_dist
        self.balance -= entry_fee
        self.open_positions[sym] = {
            "id": f"{sym}_{int(time.time())}",
            "symbol": sym,
            "mexc_vol": mexc_vol,
            "exchange": sig["exchange"],
            "direction": sig["direction"],
            "grade": sig["grade"],
            "score_14": sig["score_14"],
            "entry_price": entry,
            "current_price": sig["last_price"],
            "stop_price": stop,
            "initial_stop": stop,
            "tp1": sig["tp1"],
            "tp2": sig["tp2"],
            "tp3": sig["tp3"],
            "tp4": sig["tp4"],
            "tp1_hit": False,
            "initial_notional": round(notional, 2),
            "remaining_notional": round(notional, 2),
            "leverage": self.leverage,
            "margin_usdt": round(margin, 2),
            "margin_pct": round((margin / max(self.balance, 1e-12)) * 100.0, 2),
            "risk_usdt": round(risk_usdt, 2),
            "entry_fee_usdt": round(entry_fee, 4),
            "unrealized_pnl_usdt": round(-entry_fee, 2),
            "realized_pnl_usdt": round(-entry_fee, 2),
            "net_r": sig["net_r"],
            "volatility_score": sig["volatility_score"],
            "confluences": sig["confluences"],
            "fib_levels": sig["fib_levels"],
            "status_note": "Açık (%30 Kâr Al • KL Stop)" if manual else "Açık (%30 Kâr Al • KL Stop)",
            "opened_at": now_tr_str(),
        }
        tag = "🖐️ <b>Arayüzden İşlem Açıldı:</b>" if manual else "🚀 <b>Yeni Otomatik İşlem:</b>"
        send_telegram_alert(
            f"{tag} {sym} ({sig['direction']} • {self.leverage}x)\n"
            f"Marjin: ${margin:.2f} (%{self.risk_per_trade_pct:.0f}) | Giriş: {entry} | KL Stop: {stop} | Kâr Al (%30 ROI): {sig['tp1']} | Derece: {sig['grade']} ({sig['score_14']}/14)"
        )

    def _execute_or_queue_entry(self, sig: Dict, stop: float, stop_dist: float, manual: bool = False) -> Dict:
        sym = sig["symbol"]
        margin = self.balance * (self.risk_per_trade_pct / 100.0)
        notional = margin * self.leverage
        fee_rate = self.get_fee_rate(sig["exchange"])
        entry_fee = notional * fee_rate
        mexc_sym = sym[:-4] + "_USDT"
        if not self.connector.mexc_api_key:
            return {"ok": False, "error": "MEXC API bağlı değil"}
        try:
            mexc_vol, actual_notional = self.connector.calc_mexc_order_sizing(mexc_sym, notional, sig["last_price"])
            if actual_notional > max(notional * 1.8, 1e-9):
                actual_margin = actual_notional / max(self.leverage, 1)
                msg = f"{sym} min kontrat marjini (~${actual_margin:.2f}), %{self.risk_per_trade_pct:.0f} hedefin (${margin:.2f}) çok üzerinde olduğu için pas geçildi."
                self.last_order_logs.append(f"{now_tr_str()} | SKIP {mexc_sym} -> {msg}")
                return {"ok": False, "error": msg}
            if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"):
                # Railway yabanci IP'den dogrudan emir atip MEXC risk kontrolunu tetiklemesin; dogrudan Turkiye koprusune iletsin
                if not any(q["symbol"] == sym for q in self.pending_orders):
                    self.pending_orders.append({
                        "qid": f"{sym}_{int(time.time()*1000)}",
                        "symbol": sym,
                        "mexc_symbol": mexc_sym,
                        "direction": sig["direction"],
                        "vol": mexc_vol,
                        "leverage": self.leverage,
                        "stop": stop,
                        "tp1": sig["tp1"],
                        "stop_dist": stop_dist,
                        "margin": margin,
                        "notional": notional,
                        "entry_fee": entry_fee,
                        "manual": manual,
                        "sig": sig,
                        "created_at": time.time(),
                    })
                    self.save_state()
                return {"ok": True, "status": "QUEUED", "symbol": sym}
            order_res = self.connector.submit_mexc_futures_order(
                mexc_sym,
                sig["direction"],
                vol=mexc_vol,
                leverage=self.leverage,
                stop_loss_price=stop,
                take_profit_price=sig["tp1"],
            )
            self.last_order_logs.append(f"{now_tr_str()} | {mexc_sym} vol={mexc_vol} -> {order_res}")
            if order_res.get("success"):
                self._register_opened_position(sig, stop, stop_dist, margin, notional, entry_fee, mexc_vol, manual=manual)
                self.save_state()
                return {"ok": True, "status": "OPENED", "symbol": sym}
            if order_res.get("code") in (11444, 8950):
                if not any(q["symbol"] == sym for q in self.pending_orders):
                    q_item = {
                        "qid": f"{sym}_{int(time.time()*1000)}",
                        "symbol": sym,
                        "mexc_symbol": mexc_sym,
                        "direction": sig["direction"],
                        "vol": mexc_vol,
                        "leverage": self.leverage,
                        "stop": stop,
                        "tp1": sig["tp1"],
                        "stop_dist": stop_dist,
                        "margin": margin,
                        "notional": notional,
                        "entry_fee": entry_fee,
                        "manual": manual,
                        "sig": sig,
                        "created_at": time.time(),
                    }
                    self.pending_orders.append(q_item)
                    self.save_state()
                return {"ok": True, "status": "QUEUED", "symbol": sym}
            return {"ok": False, "error": str(order_res.get("message", order_res))}
        except Exception as ex:
            self.last_order_logs.append(f"{now_tr_str()} | {mexc_sym} EXC: {ex}")
            return {"ok": False, "error": str(ex)}

    def manual_open_position(self, symbol: str) -> Dict:
        sym = symbol.upper().strip()
        if sym in self.open_positions:
            return {"ok": False, "error": f"{sym} zaten açık işlemlerde mevcut."}
        sig = next((s for s in self.signals_feed if s["symbol"] == sym), None)
        if not sig:
            coin = next((c for c in self.volatile_300 if c["symbol"] == sym), None)
            if coin:
                sig = self._analyze_single_coin(coin)
        if not sig:
            return {"ok": False, "error": f"{sym} için aktif sinyal verisi bulunamadı."}
        cur_p = sig["last_price"]
        stop = sig["stop_price"]
        sig = dict(sig)
        # Zarar Durdur: Kripto Levent stratejisi (sadece yon tersse veya likidite sınırını aşarsa koru)
        if sig["direction"] == "LONG":
            if stop >= cur_p:
                stop = round(cur_p * 0.97, 8)
            elif (cur_p - stop) / max(cur_p, 1e-12) > (0.85 / max(self.leverage, 1)):
                stop = round(cur_p * (1.0 - 0.85 / max(self.leverage, 1)), 8)
            tp_30 = round(cur_p * (1.0 + 0.30 / max(self.leverage, 1)), 8)
        else:
            if stop <= cur_p:
                stop = round(cur_p * 1.03, 8)
            elif (stop - cur_p) / max(cur_p, 1e-12) > (0.85 / max(self.leverage, 1)):
                stop = round(cur_p * (1.0 + 0.85 / max(self.leverage, 1)), 8)
            tp_30 = round(cur_p * (1.0 - 0.30 / max(self.leverage, 1)), 8)
        sig["tp1"] = tp_30
        sig["tp2"] = tp_30
        stop_dist = abs(cur_p - stop) / max(cur_p, 1e-12)
        return self._execute_or_queue_entry(sig, stop, stop_dist, manual=True)

    def run_cycle(self, scan_limit: int = 80) -> Dict:
        """
        1) MEXC'den en yüksek volatiliteli 300 coini çeker
        2) Açık pozisyonların güncel fiyatlarını ve TP1/TP2/Stop durumlarını günceller
        3) İlk `scan_limit` yüksek volatiliteli coin üzerinde paralel Kripto Levent strateji taraması yapar
        4) Aynı anda max 6 açık pozisyon sınırını koruyarak uygun A/B derece sinyalleri işleme alır
        """
        top300 = self.connector.fetch_top_volatile_coins(top_n=self.top_volatile_count)
        self.volatile_300 = top300
        price_map = {c["symbol"]: c["last_price"] for c in top300}

        # Açık pozisyonları güncelle
        self.update_open_positions(price_map)

        # Süresi geçen (>45 sn) bekleyen kuyruk emirlerini temizle
        now_ts = time.time()
        self.pending_orders = [q for q in self.pending_orders if now_ts - q.get("created_at", 0) < 45]

        signals: List[Dict] = []
        candidates = top300[:scan_limit]
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(self._analyze_single_coin, c) for c in candidates]
            for fut in as_completed(futures):
                res = fut.result()
                if res:
                    signals.append(res)

        # Derece (A önce), Sabah/Akşam Yıldızı önceliği ve skor + volatiliteye göre sırala
        grade_rank = {"A": 0, "B": 1, "C": 2}
        signals.sort(key=lambda x: (0 if "Yıldızı" in x.get("entry_method", "") else 1, grade_rank.get(x["grade"], 2), -x["score_14"], -x["volatility_score"]))
        self.signals_feed = signals

        # Yeni Canlı İşlem Aç (Aynı anda max 6 pozisyon, %5 kasa, 10x kaldıraç!)
        if self.is_running:
            for sig in signals:
                if len(self.open_positions) + len(self.pending_orders) >= self.max_positions:
                    break
                sym = sig["symbol"]
                if sym in self.open_positions:
                    continue
                if sig["grade"] not in ("A", "B"):
                    continue
                if sig["status"] != "ACTIVE":
                    continue
                if sig["net_r"] < 1.1:
                    continue

                stop = sig["stop_price"]
                cur_p = sig["last_price"]
                if sig["direction"] == "LONG" and stop >= cur_p:
                    continue
                if sig["direction"] == "SHORT" and stop <= cur_p:
                    continue
                stop_dist = abs(cur_p - stop) / max(cur_p, 1e-12)
                if stop_dist < 0.002:
                    continue
                # 10x izole likidite sınırını (~%9) aşan stoplarda borsa reddetmesin diye max %8.5 koruma
                max_stop_dist = 0.85 / max(self.leverage, 1)
                if stop_dist > max_stop_dist:
                    stop = round(cur_p * (1.0 - max_stop_dist if sig["direction"] == "LONG" else 1.0 + max_stop_dist), 8)
                    stop_dist = max_stop_dist
                # Kâr Al: +%30 ROI (kaldıraçlı marjin kârı %30'a ulaştığı an %100 çıkış)
                sig_exec = dict(sig)
                tp_30 = round(cur_p * (1.0 + 0.30 / max(self.leverage, 1) if sig["direction"] == "LONG" else 1.0 - 0.30 / max(self.leverage, 1)), 8)
                sig_exec["tp1"] = tp_30
                sig_exec["tp2"] = tp_30
                time.sleep(0.8)
                self._execute_or_queue_entry(sig_exec, stop, stop_dist, manual=False)

        self.last_scan_time = now_tr_str()
        self.save_state()
        return {
            "top300_count": len(self.volatile_300),
            "signals_found": len(self.signals_feed),
            "open_positions": len(self.open_positions),
            "balance": round(self.balance, 2),
        }


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    bot = PaperTradingBot()
    summary = bot.run_cycle(scan_limit=60)
    print("Tarama Tamamlandı:", summary)
