#!/usr/bin/env python3
"""Unit test untuk polyester_volume_bot.py — audit ronde 3.

Jalankan:  python -m unittest test_polyester_volume_bot -v
(dari ~/workspace/polyester, pakai venv yang punya polyester-sdk==0.32.0)

Mencakup yang diminta Vanilla (ronde 3 + ronde 4):
- fee base, fee quote, rebate (pemetaan fee_asset 'base'/'quote')
- akumulasi fee BUY + SELL
- order tidak ditemukan (client id vs order id)
- timeout settlement + pemulihan
- BUY gagal berulang (batas NotAdmitted)
- partial fill (SELL sebagian, sisa dari saldo live)
- target volume (loop dari volume aktual, bukan estimasi trip)
- parser .env bawaan
- ronde 4: BUY settled + SELL gagal (volume + fee BUY tetap tercatat),
  fee enum tak dikenal (fail-closed), fee SELL dalam base ditolak,
  pagination > 5 halaman, token pagination berulang, AOP awal vs akhir
- ronde 5: DRY_RUN terkunci (env tidak bisa mematikan), target volume 0
  ditolak + di bawah threshold diperingatkan, fee rates tak terbaca
  (STOP, tanpa asumsi reserve), fee kosong nonzero + qty/price kosong
  (fail-closed), pengaman cancel_all Subaccount (startup + shutdown),
  target volume hanya dikonfirmasi angka server
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import polyester_volume_bot as b

D = Decimal


def trade(qty, price, fee_e18="0", fee_asset="", rebate=False):
    return SimpleNamespace(qty=D(qty), price=D(price),
                           fee_amount_e18=fee_e18, fee_asset=fee_asset,
                           fee_is_rebate=rebate)


def fake_cfg(status="PAIR_STATUS_ENABLED"):
    raw = {"symbol": "BTC-USDT", "symbolId": 1, "status": status,
           "pair": {"minNotionalQuote": "5", "tickSize": "0.01",
                    "stepSize": "0.00000001", "minQtyBase": "0.00001"}}
    limits = SimpleNamespace(symbol="BTC-USDT", symbol_id=1,
                             max_order_notional_quote="5000000",
                             max_market_notional_quote="1000000",
                             max_open_orders_per_pair=200)
    return SimpleNamespace(raw={"pairs": [raw]}, pair_order_limits=[limits],
                           assets=[SimpleNamespace(asset="BTC", ledger_id=3),
                                   SimpleNamespace(asset="USDT", ledger_id=1)])


class FakeClient:
    """Client tiruan dengan settlement jujur.

    Mekanisme fee yang disimulasikan (sesuai validasi proto OrderIntent
    di polyester-sdk==0.32.0 — SELL wajib pakai QUOTE fee asset):
    - BUY: base masuk = gross - fee base (signed); quote keluar =
      notional + fee quote (signed). Fee base "keluar dari base yang
      diterima" (Order._quote_used_scaled).
    - SELL: base keluar HANYA sebesar kuantitas order (gross); fee
      (selalu quote) dipotong dari hasil quote. Fee SELL dalam base
      TIDAK MUNGKIN — tidak disimulasikan, dan fills_summary menolaknya.
    Saldo tidak pernah negatif dalam model ini.
    """

    def __init__(self, *, buy_fills, sell_fills, volume_30d="10000",
                 aop_30d="60000", quote_avail="100000"):
        self.buy_fills = buy_fills
        self.sell_fills = sell_fills
        self.base_avail = D("0")
        self.base_reserved = D("0")  # base yang di-reserve SELL yang masih working
        self.quote_avail = D(quote_avail)
        self.created = []
        self.n_orders = 0
        self.wait_side_effects = []
        self.get_behavior = "ok"  # ok | not_found | error
        self.create_error = None
        self.list_open_error = False  # kalau True: list_open melempar
        self.volume_30d = volume_30d
        self.aop_30d = aop_30d
        self.volume_quality = ("complete", 0)  # (status, incomplete_hours)
        self.aop_quality = ("complete", 0)
        self.vip_status_calls = 0
        self.aop_sequence = None  # kalau diisi: AOP per panggilan ke-1, ke-2, ...
        self.volume_sequence = None  # kalau diisi: volume 30d per panggilan
        self.tier_sequence = None  # kalau diisi: tier server per panggilan
        self.volume_tier_sequence = None  # kalau diisi: volume_tier per panggilan
        self.aop_tier_sequence = None  # kalau diisi: aop_tier per panggilan
        self.vip_status_error_on_call = None  # kalau diisi N: panggilan ke-N melempar
        self.balances_calls = 0
        self.balances_error_on_call = None  # kalau diisi N: baca saldo ke-N melempar
        self.balance_override_on_call = None  # kalau diisi N: baca saldo ke-N mengembalikan available override
        self.balance_override_value = D("0")
        self.open_pages = {None: ([], None)}  # token -> (orders, next_token)
        self.open_pages_sequence = None  # kalau diisi: daftar page-dict per panggilan list_open
        self.list_open_calls = []
        self.cancel_all_called = False
        self.cancel_calls = []
        self.orders = SimpleNamespace(
            create=self._create,
            wait_for_order_trades_complete=self._wait,
            get=self._get,
            cancel=self._cancel,
            cancel_all=self._cancel_all,
            list_open=self._list_open,
        )
        self.vip = SimpleNamespace(
            list_vip_tiers=lambda: SimpleNamespace(tiers=[
                SimpleNamespace(tier=0, volume_threshold_usd="0",
                                aop_threshold_usd=None,
                                maker_fee_rate_percent="0.1",
                                taker_fee_rate_percent="0.15"),
                SimpleNamespace(tier=1, volume_threshold_usd="100000",
                                aop_threshold_usd="50000",
                                maker_fee_rate_percent="0.08",
                                taker_fee_rate_percent="0.135"),
            ]),
            get_vip_status=self._vip_status,
        )
        self.market_data = SimpleNamespace(
            get_spot_config=lambda: fake_cfg())
        self.fee_sub_fails = False  # kalau True: baca fee scope Sub melempar
        self.fee_taker_override = None  # kalau diisi: taker baris fee diganti
        self.fees = SimpleNamespace(get_spot_fee_rates=self._fee_rates)
        self.balances = SimpleNamespace(list=self._balances_list)

    def _fee_rates(self, **kw):
        if kw.get("sub_account_id") is not None and self.fee_sub_fails:
            raise RuntimeError(
                "This API key is scoped to the root account and cannot "
                "read sub-accounts.")
        taker = (self.fee_taker_override
                 if self.fee_taker_override is not None else "0.15")
        return SimpleNamespace(fee_rates=[
            SimpleNamespace(symbol="BTC-USDT", maker_fee_rate_percent="0.1",
                            taker_fee_rate_percent=taker, vip_tier=0,
                            reserve_fee_rate_percent="0.2")])

    def _balances_list(self, **kw):
        self.balances_calls += 1
        if self.balances_error_on_call == self.balances_calls:
            raise RuntimeError("balances down")
        base = self.base_avail
        if self.balance_override_on_call == self.balances_calls:
            base = self.balance_override_value
        def u128(amount: Decimal) -> str:
            return str(int(amount * D(10) ** 18))
        return SimpleNamespace(balances=[
            SimpleNamespace(asset_id=1, trading=u128(self.quote_avail),
                            funding="0", reserved="0",
                            available=u128(self.quote_avail)),
            SimpleNamespace(asset_id=3, trading=u128(self.base_avail),
                            funding="0", reserved=u128(self.base_reserved),
                            available=u128(base)),
        ])

    def _create(self, **kw):
        if self.create_error is not None:
            raise self.create_error
        self.n_orders += 1
        order_id = f"ord-{self.n_orders}"
        rec = {"order_id": order_id, **kw}
        self.created.append(rec)
        if kw.get("side") == "sell":
            # Kuantitas SELL di-RESERVE saat order dibuat: available
            # tidak lagi mencerminkan base yang dipegang sampai order
            # settle (keluar akun) atau dibatalkan (kembali ke available).
            qty = D(str(kw.get("qty", "0")))
            self.base_avail -= qty
            self.base_reserved += qty
        return SimpleNamespace(order_id=order_id)

    def _fills_for(self, side):
        return self.buy_fills if side == "buy" else self.sell_fills

    def _fills_for_order(self, rec):
        """Fills untuk satu order — tidak pernah melebihi kuantitas order.

        Server tidak pernah mengisi lebih dari qty yang dikirim; kalau
        fills yang dikonfigurasi lebih besar (mis. SELL 0.01 padahal
        order cuma 0.009985 karena fee BUY dalam base), diskalakan ke
        bawah secara proporsional (termasuk fee-nya). Tanpa ini, fake
        menciptakan saldo negatif yang tidak realistis.
        """
        fills = self._fills_for(rec["side"])
        if rec["side"] != "sell":
            return fills
        order_qty = D(str(rec.get("qty", "0")))
        total = sum((f.qty for f in fills), D("0"))
        if total <= 0 or total <= order_qty:
            return fills
        factor = order_qty / total
        scaled = []
        for f in fills:
            scaled.append(SimpleNamespace(
                qty=f.qty * factor, price=f.price,
                fee_amount_e18=str(int(D(str(f.fee_amount_e18 or "0")) * factor)),
                fee_asset=f.fee_asset, fee_is_rebate=f.fee_is_rebate))
        return scaled

    def _seq_value(self, seq, default):
        if not seq:
            return default
        idx = min(self.vip_status_calls - 1, len(seq) - 1)
        return seq[idx]

    def _vip_status(self):
        self.vip_status_calls += 1
        if self.vip_status_error_on_call == self.vip_status_calls:
            raise RuntimeError("VIP status endpoint down")
        return SimpleNamespace(
            tier=self._seq_value(self.tier_sequence, 0),
            volume_tier=self._seq_value(self.volume_tier_sequence, 0),
            aop_tier=self._seq_value(self.aop_tier_sequence, 0),
            settled_volume_30d_usd=self._seq_value(self.volume_sequence,
                                                   self.volume_30d),
            average_aop_30d_usd=self._seq_value(self.aop_sequence, self.aop_30d),
            settled_volume_quality=self._quality_ns(self.volume_quality),
            average_aop_quality=self._quality_ns(self.aop_quality),
            next_tier_thresholds=SimpleNamespace(
                tier=1, volume_threshold_usd="100000",
                aop_threshold_usd="50000"),
            metrics_as_of=None)

    @staticmethod
    def _quality_ns(q):
        if q is None:
            return None
        status, missing = q
        return SimpleNamespace(status=status, incomplete_hours=missing)

    def _list_open(self, *, sub_account_id=None, page_token=None, **kw):
        if self.list_open_error:
            raise RuntimeError("list_open down")
        self.list_open_calls.append(page_token)
        if self.open_pages_sequence:
            pages = self.open_pages_sequence.pop(0)
        else:
            pages = self.open_pages
        orders, next_token = pages.get(page_token, ([], None))
        return SimpleNamespace(orders=orders, next_page_token=next_token)

    def _cancel(self, **kw):
        key = kw.get("key")
        cid = getattr(key, "value", None)
        self.cancel_calls.append(cid)
        rec = next((c for c in self.created
                    if c.get("client_order_id") == cid), None)
        if (rec is not None and rec.get("side") == "sell"
                and not rec.get("settled") and not rec.get("canceled")):
            # SELL yang masih working dibatalkan: qty yang di-reserve
            # kembali ke available.
            qty = D(str(rec.get("qty", "0")))
            self.base_avail += qty
            self.base_reserved -= qty
            rec["canceled"] = True
        return SimpleNamespace(status="canceled")

    def _cancel_all(self, **kw):
        self.cancel_all_called = True
        return SimpleNamespace(status="ok")

    def _apply_settlement(self, side, fills, order_qty=D("0")):
        try:
            notional, gross, net, fees = b.fills_summary(
                fills, "BTC", "USDT", side=side)
        except ValueError:
            # Fill tidak valid: saldo tidak bisa dihitung dari fills —
            # jangan tebak. Bot akan fail-closed saat membaca fills yang
            # sama; pemulihan posisi diuji lewat jalur itu.
            return
        if side == "buy":
            self.base_avail += net
            self.quote_avail -= notional + fees.get("USDT", D("0"))
        else:
            # Fee SELL selalu quote: base keluar hanya sebesar qty order,
            # fee dipotong dari hasil quote. Qty yang tidak terisi
            # dikembalikan dari reserved ke available.
            self.base_reserved -= order_qty
            self.base_avail += (order_qty - gross)
            self.quote_avail += notional - fees.get("USDT", D("0"))

    def _wait(self, *, key, sub_account_id=None, timeout=None):
        if self.wait_side_effects:
            effect = self.wait_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            if callable(effect):
                effect()
        order_id = key.value
        rec = next(c for c in self.created if c["order_id"] == order_id)
        fills = self._fills_for_order(rec)
        self._apply_settlement(rec["side"], fills,
                               D(str(rec.get("qty", "0"))))
        rec["settled"] = True
        return SimpleNamespace(
            order=SimpleNamespace(order_id=order_id, status="filled"),
            trades=fills, executions_complete=True)

    def _get(self, *, key, sub_account_id=None, include_execution_history=False):
        if self.get_behavior == "not_found":
            raise _NotFoundSentinel()
        if self.get_behavior == "error":
            raise RuntimeError("server 500")
        order_id = getattr(key, "value", None)
        rec = next((c for c in self.created
                    if c["order_id"] == order_id
                    or c.get("client_order_id") == order_id), None)
        if rec is None:
            raise _NotFoundSentinel()
        fills = self._fills_for_order(rec)
        return SimpleNamespace(
            order=SimpleNamespace(order_id=rec["order_id"], status="filled"),
            trades=fills, executions_complete=True)


class _NotFoundSentinel(Exception):
    pass


def run_main(fake, argv, sub=None):
    """Jalankan main() dengan client tiruan; kembalikan (returncode, stdout).

    `sub`: isi dengan ID Subaccount untuk menguji mode Subaccount
    (default None = mode Main Account).
    """
    buf = io.StringIO()
    with patch.object(b, "build_client", return_value=(fake, sub, fake)), \
         patch.object(b, "load_env_file", return_value=None), \
         patch.object(b, "RECOVERY_RETRY_S", 0), \
         redirect_stdout(buf):
        rc = b.main(argv)
    return rc, buf.getvalue()


class TestFeeMapping(unittest.TestCase):
    def test_fee_base_deducted_from_net(self):
        # BUY 0.01 BTC @100000 ($1000), fee 0.000015 BTC (fee_asset 'base')
        fills = [trade("0.01", "100000", "15000000000000", "base")]
        n, g, net, fees = b.fills_summary(fills, "BTC", "USDT")
        self.assertEqual(n, D("1000"))
        self.assertEqual(g, D("0.01"))
        self.assertEqual(net, D("0.009985"))
        self.assertEqual(fees, {"BTC": D("0.000015")})

    def test_fee_quote_leaves_net_unchanged(self):
        fills = [trade("0.01", "100000", "1500000000000000000", "quote")]
        n, g, net, fees = b.fills_summary(fills, "BTC", "USDT")
        self.assertEqual(net, D("0.01"))
        self.assertEqual(fees, {"USDT": D("1.5")})

    def test_rebate_adds_to_net(self):
        fills = [trade("0.01", "100000", "5000000000000000", "base", rebate=True)]
        n, g, net, fees = b.fills_summary(fills, "BTC", "USDT")
        self.assertEqual(net, D("0.015"))
        self.assertEqual(fees, {"BTC": D("-0.005")})

    def test_resolve_fee_asset(self):
        self.assertEqual(b.resolve_fee_asset("base", "BTC", "USDT"), "BTC")
        self.assertEqual(b.resolve_fee_asset("quote", "BTC", "USDT"), "USDT")
        self.assertIsNone(b.resolve_fee_asset("", "BTC", "USDT"))
        self.assertIsNone(b.resolve_fee_asset(None, "BTC", "USDT"))
        # Nilai lain -> fail-closed, bukan dianggap simbol aset.
        with self.assertRaises(ValueError):
            b.resolve_fee_asset("BTC", "BTC", "USDT")
        with self.assertRaises(ValueError):
            b.resolve_fee_asset("USDT", "BTC", "USDT")
        with self.assertRaises(ValueError):
            b.resolve_fee_asset("weird", "BTC", "USDT")

    def test_fee_accumulation_not_overwritten(self):
        total: dict[str, Decimal] = {}
        b.add_fees(total, {"BTC": D("0.000015"), "USDT": D("1.5")})
        b.add_fees(total, {"BTC": D("0.00002"), "USDT": D("1.0")})
        self.assertEqual(total, {"BTC": D("0.000035"), "USDT": D("2.5")})
        # Kode lama {**buy, **sell} akan menghasilkan BTC 0.00002 (tertimpa).
        merged = {**{"BTC": D("0.000015")}, **{"BTC": D("0.00002")}}
        self.assertEqual(merged["BTC"], D("0.00002"))


class TestRecovery(unittest.TestCase):
    def test_client_id_not_found_three_times_then_not_admitted(self):
        fake = FakeClient(buy_fills=[], sell_fills=[])
        fake.get_behavior = "not_found"
        with patch("polyester.is_not_found", return_value=True), \
             patch.object(b, "RECOVERY_RETRY_S", 0):
            with self.assertRaises(b.NotAdmittedError):
                b.recover_order(
                    fake, lambda: b.get_by_client_id(fake, "vol-x-buy-1", None),
                    None, "BUY", not_admitted_ok=True)

    def test_order_id_not_found_is_unknown_not_not_admitted(self):
        fake = FakeClient(buy_fills=[], sell_fills=[])
        fake.get_behavior = "error"  # bukan not-found: pembacaan gagal
        with patch("polyester.is_not_found", return_value=False), \
             patch.object(b, "RECOVERY_RETRY_S", 0):
            with self.assertRaises(b.UnknownOutcomeError):
                b.recover_order(
                    fake, lambda: b.get_by_order_id(fake, "ord-1", None),
                    None, "BUY", not_admitted_ok=False)

    def test_timeout_then_recover_by_order_id(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [Exception("timeout")]
        state, fills = b.run_order_with_recovery(
            fake, lambda: fake.orders.create(symbol="BTC-USDT", side="buy",
                                             order_type="market",
                                             max_quote_debit="1000",
                                             sub_account_id=None,
                                             client_order_id="vol-t-buy-1"),
            "vol-t-buy-1", None, "BUY")
        self.assertEqual(len(fills), 1)
        self.assertEqual(state.order.status, "filled")

    def test_timeout_and_order_unreadable_is_unknown(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[])
        fake.wait_side_effects = [Exception("timeout")]
        fake.get_behavior = "error"
        with patch("polyester.is_not_found", return_value=False), \
             patch.object(b, "RECOVERY_RETRY_S", 0):
            with self.assertRaises(b.UnknownOutcomeError):
                b.run_order_with_recovery(
                    fake, lambda: fake.orders.create(
                        symbol="BTC-USDT", side="buy", order_type="market",
                        max_quote_debit="1000", sub_account_id=None,
                        client_order_id="vol-t-buy-2"),
                    "vol-t-buy-2", None, "BUY")


class TestMainLoop(unittest.TestCase):
    def test_buy_not_admitted_five_times_stops(self):
        fake = FakeClient(buy_fills=[], sell_fills=[])
        fake.create_error = RuntimeError("transport timeout")
        fake.get_behavior = "not_found"
        with patch("polyester.mutation_outcome_unknown", return_value=True), \
             patch("polyester.is_not_found", return_value=True):
            rc, out = run_main(
                fake, ["--live", "--leg", "1000", "--tier", "1",
                       "--max-trips", "200", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("5x beruntun", out)
        self.assertEqual(fake.n_orders, 0)  # create selalu gagal sebelum tercatat

    def test_partial_sell_stops_with_live_leftover(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.004", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("SELL terisi sebagian", out)
        self.assertIn("SISA POSISI: 0.006 BTC", out)
        # Hanya 1 BUY + 1 SELL, tidak ada BUY lagi setelah partial.
        self.assertEqual(fake.n_orders, 2)

    def test_sell_fee_in_quote_deducted_from_proceeds(self):
        # BUY 0.01 BTC (tanpa fee), SELL 0.01 BTC dengan fee 1.5 USDT
        # (fee_asset 'quote'): base keluar tepat 0.01 — tidak ada sisa,
        # tidak ada saldo negatif; fee tercatat di laporan.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "1500000000000000000", "quote")])
        # Server akhir mengonfirmasi volume 12000 (awal 10000 + 2000).
        fake.volume_sequence = ["10000", "12000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertNotIn("SISA POSISI", out)
        self.assertIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)
        self.assertEqual(fake.base_avail, D("0"))
        self.assertGreaterEqual(fake.quote_avail, D("0"))
        self.assertIn("USDT", out)  # fee SELL tercatat

    def test_sell_fee_in_base_rejected(self):
        # SELL dengan fee_asset 'base' tidak mungkin (validasi proto
        # OrderIntent: SELL wajib QUOTE fee asset) -> fail-closed.
        fills = [trade("0.01", "100000", "15000000000000", "base")]
        with self.assertRaises(ValueError):
            b.fills_summary(fills, "BTC", "USDT", side="sell")
        # BUY dengan fee base tetap sah.
        b.fills_summary(fills, "BTC", "USDT", side="buy")

    def test_unknown_fee_enum_fail_closed(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "15000000000000", "weird")],
            sell_fills=[])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("FAIL-CLOSED", out)
        self.assertIn("fee_asset tidak dikenal", out)
        self.assertEqual(fake.n_orders, 1)  # SELL tidak pernah dicoba

    def test_buy_settled_sell_failed_volume_counted(self):
        # BUY settled ($1000), SELL gagal total (timeout + order tidak
        # bisa dibaca): volume BUY tetap tercatat, posisi dilaporkan.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, Exception("timeout")]
        fake.get_behavior = "error"
        with patch("polyester.is_not_found", return_value=False), \
             patch.object(b, "RECOVERY_RETRY_S", 0):
            rc, out = run_main(
                fake, ["--live", "--leg", "1000", "--tier", "1",
                       "--target-volume", "12000",
                       "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("volume aktual ditambah $1000", out)
        self.assertIn("SELL gagal", out)
        self.assertIn("SISA POSISI: 0.01 BTC", out)
        self.assertEqual(fake.n_orders, 2)  # 1 BUY + 1 SELL, tanpa BUY lagi

    def test_buy_settled_sell_failed_fee_recorded(self):
        # Sama seperti di atas, tapi BUY ber-fee base 0.000015 BTC:
        # fee BUY harus tetap tercatat walau SELL gagal.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "15000000000000", "base")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, Exception("timeout")]
        fake.get_behavior = "error"
        with patch("polyester.is_not_found", return_value=False), \
             patch.object(b, "RECOVERY_RETRY_S", 0):
            rc, out = run_main(
                fake, ["--live", "--leg", "1000", "--tier", "1",
                       "--target-volume", "12000",
                       "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Fee tercatat", out)
        self.assertIn("0.000015", out)
        self.assertIn("volume aktual ditambah $1000", out)

    def test_pagination_more_than_five_pages(self):
        # 7 halaman list_open (dulu cuma 5 halaman pertama yang dibaca):
        # verifikasi shutdown harus memeriksa semuanya.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.open_pages = {
            None: ([], "t1"), "t1": ([], "t2"), "t2": ([], "t3"),
            "t3": ([], "t4"), "t4": ([], "t5"), "t5": ([], "t6"),
            "t6": ([], None),
        }
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.list_open_calls), 7)
        self.assertEqual(fake.list_open_calls,
                         [None, "t1", "t2", "t3", "t4", "t5", "t6"])
        self.assertIn("[shutdown] tidak ada order bot yang tersisa.", out)

    def test_repeated_pagination_token(self):
        # Token berulang -> verifikasi tidak bisa dipercaya -> rc 2.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.open_pages = {None: ([], "t1"), "t1": ([], "t1")}
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("page_token berulang", out)

    def test_aop_start_end_differ(self):
        # AOP awal 60000, AOP akhir (baca ulang) 61000: laporan akhir
        # harus menunjukkan keduanya, bukan cuma snapshot awal.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.aop_sequence = ["60000", "61000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Rata-rata AOP 30 hari: awal $60000 -> akhir $61000", out)

    def test_target_volume_driven_by_actual_fills(self):
        # Sisa volume $2000, leg $1000. Tiap trip: BUY $1000 + SELL $990
        # (harga jual 99000) = $1990 < $2000 -> butuh 2 trip, bukan 1
        # seperti perkiraan trips_needed.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "99000", "0", "")],
            volume_30d="10000")
        # Server akhir mengonfirmasi 10000 + 3980 = 13980.
        fake.volume_sequence = ["10000", "13980"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("2 round trip selesai", out)
        self.assertIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)

    def test_target_not_claimed_when_actual_volume_short(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "99000", "0", "")],
            volume_30d="10000")
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Target volume BELUM tercapai", out)
        self.assertNotIn("Target volume TERCAPAI", out)


class TestRound5(unittest.TestCase):
    """Audit ronde 5: DRY_RUN terkunci, fee asset '?' dihapus, reserve
    fee tanpa asumsi, validasi fill, pengaman cancel_all Subaccount,
    laporan volume server vs estimasi lokal."""

    def test_dry_run_locked_env_cannot_disable(self):
        # DRY_RUN=0 di env TIDAK BOLEH mematikan dry-run.
        self.assertTrue(b.parse_args([]).dry_run)
        with patch.dict(os.environ, {"DRY_RUN": "0"}):
            self.assertTrue(b.parse_args([]).dry_run)
            fake = FakeClient(
                buy_fills=[trade("0.01", "100000", "0", "")],
                sell_fills=[trade("0.01", "100000", "0", "")])
            rc, out = run_main(fake, ["--leg", "1000", "--tier", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("DRY RUN", out)
        self.assertIn("DIABAIKAN", out)
        self.assertEqual(fake.n_orders, 0)
        # Hanya --live yang mematikan dry-run.
        self.assertFalse(b.parse_args(["--live"]).dry_run)

    def test_target_volume_zero_rejected(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("harus lebih besar dari 0", out)
        self.assertEqual(fake.n_orders, 0)

    def test_target_volume_below_threshold_warns(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "50000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("di bawah threshold tier 1 ($100000)", out)

    def test_fee_rates_unreadable_stops(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])

        def _boom(**kw):
            raise RuntimeError("fee endpoint down")

        fake.fees = SimpleNamespace(get_spot_fee_rates=_boom)
        rc, out = run_main(fake, ["--live", "--leg", "1000", "--tier", "1"])
        self.assertEqual(rc, 2)
        self.assertIn("Reserve fee", out)
        self.assertEqual(fake.n_orders, 0)

    def test_fee_rates_fallback_to_main_scope(self):
        # Key Main tidak boleh baca fee Subaccount -> fallback ke fee root
        # (account="main"), yang lolos cek katalog tier. Dry-run jalan.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.fee_sub_fails = True
        rc, out = run_main(
            fake, ["--leg", "500", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"], sub="sub-1")
        self.assertEqual(rc, 0)
        self.assertIn("fee rates dipakai dari scope Main", out)
        self.assertIn("DRY RUN", out)
        self.assertEqual(fake.n_orders, 0)

    def test_fee_rates_taker_mismatch_stops(self):
        # Taker baris fee beda dengan katalog tier -> jangan dipakai, STOP.
        # Bukan asumsi: dua scope mengembalikan taker yang sama-sama salah.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.fee_taker_override = "0.99"
        rc, out = run_main(fake, ["--live", "--leg", "1000", "--tier", "1"])
        self.assertEqual(rc, 2)
        self.assertIn("Reserve fee", out)
        self.assertEqual(fake.n_orders, 0)

    def test_spot_config_flat_pair_fields(self):
        # Bentuk API 0.93.12 (live 1 Des 2026): field pair di top-level
        # node, bukan di sub-objek "pair".
        raw = {"symbol": "BTC-USDT", "symbolId": 1,
               "status": "PAIR_STATUS_ENABLED",
               "minNotionalQuote": "5", "tickSize": "0.01",
               "stepSize": "0.00000001", "minQtyBase": "0.00001"}
        limits = SimpleNamespace(symbol="BTC-USDT", symbol_id=1,
                                 max_order_notional_quote="5000000",
                                 max_market_notional_quote="1000000",
                                 max_open_orders_per_pair=200)
        cfg = SimpleNamespace(
            raw={"pairs": [raw]}, pair_order_limits=[limits],
            assets=[SimpleNamespace(asset="BTC", ledger_id=3),
                    SimpleNamespace(asset="USDT", ledger_id=1)])
        fake = SimpleNamespace(
            market_data=SimpleNamespace(get_spot_config=lambda: cfg))
        _, _, rules = b.load_spot_config(fake, "BTC-USDT")
        self.assertEqual(rules.min_notional, D("5"))
        self.assertEqual(rules.tick_size, D("0.01"))
        self.assertEqual(rules.step_size, D("0.00000001"))
        self.assertEqual(rules.min_qty_base, D("0.00001"))

    def test_fee_empty_asset_nonzero_fails(self):
        # Fee nonzero + fee_asset kosong: tidak boleh dialihkan ke "?".
        fills = [trade("0.01", "100000", "15000000000000", "")]
        with self.assertRaises(ValueError):
            b.fills_summary(fills, "BTC", "USDT", side="buy")
        # Fee nol + fee_asset kosong tetap sah (tidak ada fee).
        b.fills_summary([trade("0.01", "100000", "0", "")],
                        "BTC", "USDT", side="buy")

    def test_fill_missing_qty_price_fails(self):
        no_qty = SimpleNamespace(qty=None, price=D("100000"),
                                 fee_amount_e18="0", fee_asset="",
                                 fee_is_rebate=False)
        with self.assertRaises(ValueError):
            b.fills_summary([no_qty], "BTC", "USDT", side="buy")
        no_price = SimpleNamespace(qty=D("0.01"), price=None,
                                   fee_amount_e18="0", fee_asset="",
                                   fee_is_rebate=False)
        with self.assertRaises(ValueError):
            b.fills_summary([no_price], "BTC", "USDT", side="buy")

    def test_subaccount_startup_foreign_order_stops(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        foreign = SimpleNamespace(client_order_id="manual-1",
                                  status="working", symbol_id=1)
        fake.open_pages = {None: ([foreign], None)}
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--max-trips", "1", "--sleep", "0"], sub="sub-123")
        self.assertEqual(rc, 2)
        self.assertIn("TIDAK khusus bot", out)
        self.assertEqual(fake.n_orders, 0)
        self.assertFalse(fake.cancel_all_called)

    def test_subaccount_shutdown_foreign_order_no_cancel_all(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        foreign = SimpleNamespace(client_order_id="manual-9",
                                  status="working", symbol_id=1)
        # Startup bersih, order asing muncul saat shutdown.
        fake.open_pages_sequence = [{None: ([], None)},
                                    {None: ([foreign], None)}]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"], sub="sub-123")
        self.assertEqual(rc, 2)
        self.assertIn("DIBATALKAN", out)
        self.assertFalse(fake.cancel_all_called)
        self.assertEqual(len(fake.cancel_calls), 2)  # buy + sell dibatalkan satu-satu

    def test_subaccount_clean_cancel_all_called(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"], sub="sub-123")
        self.assertEqual(rc, 0)
        self.assertTrue(fake.cancel_all_called)
        self.assertEqual(fake.cancel_calls, [])

    def test_volume_target_server_confirmed(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["10000", "12000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)
        self.assertIn("ESTIMASI LOKAL", out)

    def test_volume_target_local_only_unconfirmed(self):
        # Server akhir tetap 10000 (tertinggal): hitungan bot 12000
        # TIDAK BOLEH dinyatakan tercapai — dan local_ok saja bukan
        # dasar verdict "MENUNGGU KONFIRMASI SERVER" (harus angka server).
        # AOP sengaja 0 (jalur equity tidak lolos) supaya verdictnya
        # murni soal jalur volume.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            aop_30d="0")
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Target volume TERCAPAI menurut hitungan bot, BELUM "
                      "dikonfirmasi server", out)
        self.assertNotIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)
        self.assertNotIn("MENUNGGU KONFIRMASI SERVER", out)
        self.assertIn("BELUM LAYAK", out)

    def test_final_verdict_tier_already_granted(self):
        # Server sudah memberi tier 1 saat baca akhir -> verdictnya
        # "SUDAH TERCAPAI", bukan "LAYAK (menunggu evaluasi)".
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["10000", "12000"]
        fake.tier_sequence = [0, 1]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("VIP 1 SUDAH TERCAPAI (tier server: 1)", out)

    def test_final_verdict_tier_fields_authoritative(self):
        # Angka server sudah 12000, tapi volume_tier/aop_tier server
        # masih 0 (evaluasi per-jam belum menyusul) -> verdict BUKAN
        # "LAYAK": angka mentah tidak boleh mengalahkan evaluasi tier.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["10000", "12000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)
        self.assertIn("MENUNGGU KONFIRMASI SERVER", out)
        self.assertNotIn("LAYAK (menunggu evaluasi server per-jam)", out)
        self.assertIn("volume OK (angka server — evaluasi tier belum "
                      "menyusul)", out)

    def test_final_verdict_volume_tier_only_ok(self):
        # Ronde 6: volume_tier server 1, aop_tier 0, AOP 0 (jalur equity
        # jelas tidak lolos) -> tetap "LAYAK (menunggu evaluasi server
        # per-jam)" — satu jalur cukup.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            aop_30d="0")
        fake.volume_sequence = ["10000", "12000"]
        fake.volume_tier_sequence = [0, 1]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("LAYAK (menunggu evaluasi server per-jam)", out)
        self.assertIn("volume OK (evaluasi server)", out)

    def test_final_verdict_both_tier_fields_ok(self):
        # volume_tier dan aop_tier server sama-sama 1 -> LAYAK, menunggu
        # evaluasi per-jam berikutnya.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["10000", "12000"]
        fake.volume_tier_sequence = [0, 1]
        fake.aop_tier_sequence = [0, 1]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("LAYAK (menunggu evaluasi server per-jam)", out)
        self.assertIn("volume OK (evaluasi server)", out)

    def test_final_verdict_unreadable_final(self):
        # Baca status akhir gagal (panggilan ke-2 melempar): verdict
        # harus "TIDAK BISA DINILAI", bukan "MENUNGGU KONFIRMASI" dari
        # hitungan bot semata.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.vip_status_error_on_call = 2
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI", out)
        self.assertIn("status VIP akhir tidak terbaca", out)
        self.assertNotIn("Target volume TERCAPAI menurut hitungan bot, "
                         "BELUM dikonfirmasi server", out)

    def test_final_verdict_aop_final_unreadable(self):
        # AOP awal 60000 (>= 50000) TIDAK BOLEH dipakai menggantikan AOP
        # akhir yang tidak terbaca, DAN volume akhir server masih di
        # bawah target (jalur volume belum lolos) -> verdict "TIDAK BISA
        # DINILAI", label AOP "TIDAK TERBACA" — bukan "MENUNGGU
        # KONFIRMASI SERVER". (Ronde 6: kalau jalur volume sudah
        # terkonfirmasi server, AOP tidak terbaca TIDAK memblokir —
        # lihat test_aop_unknown_volume_confirmed.)
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["10000", "10000"]
        fake.aop_sequence = ["60000", None]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI — AOP akhir tidak terbaca", out)
        self.assertIn("AOP TIDAK TERBACA", out)
        self.assertNotIn("MENUNGGU KONFIRMASI SERVER", out)

    def test_ctrl_c_after_buy_settled_leaves_position(self):
        # Ctrl+C saat SELL sedang menunggu: BUY sudah settle (0.01 BTC),
        # SELL belum jalan — posisi harus dilaporkan sebagai SISA POSISI,
        # bukan hilang diam-diam. Pemulihan jalan SETELAH cancel +
        # verifikasi, saat reserved sudah kembali ke available.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, KeyboardInterrupt()]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("Ctrl+C", out)
        self.assertIn("SISA POSISI: 0.01 BTC", out)
        self.assertEqual(fake.base_avail, D("0.01"))  # posisi masih di tangan
        self.assertEqual(fake.base_reserved, D("0"))  # reserved sudah dilepas
        self.assertEqual(len(fake.cancel_calls), 2)  # BUY + SELL dibatalkan

    def test_ctrl_c_during_fully_reserved_sell(self):
        # Ctrl+C saat SELL 0.01 BTC sedang menunggu (fully reserved):
        # available base saat interupsi = 0 — baca saldo SEBELUM cancel
        # akan melaporkan "tidak ada posisi" (cacat lama). Pemulihan
        # baru jalan SETELAH cancel + verifikasi, saat reserved sudah
        # kembali ke available.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, KeyboardInterrupt()]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("[Ctrl+C] posisi terbuka: 0.01 BTC", out)
        self.assertIn("SISA POSISI: 0.01 BTC", out)
        # SELL dibatalkan saat shutdown, reserved kembali ke available.
        self.assertEqual(len(fake.cancel_calls), 2)
        self.assertEqual(fake.base_avail, D("0.01"))
        self.assertEqual(fake.base_reserved, D("0"))

    def test_ctrl_c_position_unverified_when_verify_fails(self):
        # Ctrl+C saat SELL menunggu + verifikasi order terbuka gagal
        # (list_open down): posisi TIDAK BOLEH dilaporkan nol — harus
        # "TIDAK TERVERIFIKASI", dan rc 2 (peringatan shutdown).
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, KeyboardInterrupt()]
        fake.list_open_error = True
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("TIDAK TERVERIFIKASI", out)
        self.assertIn("SISA POSISI: TIDAK TERVERIFIKASI", out)
        self.assertNotIn("SISA POSISI: 0.01 BTC", out)
        self.assertNotIn("tidak ada posisi terbuka", out)

    def test_ctrl_c_balance_read_failure_returns_2(self):
        # Baca saldo gagal saat pemulihan Ctrl+C (panggilan ke-3):
        # posisi TIDAK TERVERIFIKASI dan rc harus 2, bukan 0.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, KeyboardInterrupt()]
        fake.balances_error_on_call = 4  # 1 rencana + 1 awal trip + 1 sesudah BUY + 1 pemulihan
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("TIDAK TERVERIFIKASI", out)
        self.assertIn("SISA POSISI: TIDAK TERVERIFIKASI", out)

    def test_ctrl_c_external_deposit_flagged(self):
        # Deposit BTC manual 0.005 di tengah trip: saldo live naik 0.015
        # padahal fill bot hanya 0.01 — laporan harus menandai selisihnya
        # (aktivitas di luar bot), bukan diam-diam melaporkannya sebagai
        # posisi bot.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])

        def external_deposit_then_interrupt():
            fake.base_avail += D("0.005")
            raise KeyboardInterrupt()

        fake.wait_side_effects = [None, external_deposit_then_interrupt]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("SISA POSISI: 0.015 BTC", out)
        self.assertIn("di luar bot", out)

    def test_buy_unknown_outcome_partial_fill_reported(self):
        # Skenario 1: BUY terisi sebagian (0.005 BTC) tapi settlement
        # tidak bisa dipastikan (wait timeout + baca order gagal) —
        # jangan klaim posisi nol; laporkan 0.005 dari saldo live, rc 2.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.get_behavior = "error"

        def partial_fill_then_timeout():
            fake._apply_settlement("buy", [trade("0.005", "100000", "0", "")])
            raise RuntimeError("wait timeout")

        fake.wait_side_effects = [partial_fill_then_timeout]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("tidak bisa dipastikan", out)
        self.assertIn("SISA POSISI: 0.005 BTC", out)

    def test_buy_unknown_outcome_no_fill_verified_zero(self):
        # Skenario 1 (tanpa fill): BUY tidak terisi sama sekali tapi
        # hasilnya tak pasti — verifikasi lewat saldo (nol, terverifikasi),
        # tetap rc 2 karena berhenti abnormal.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.get_behavior = "error"
        fake.wait_side_effects = [RuntimeError("wait timeout")]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("tidak bisa dipastikan", out)
        self.assertIn("tidak ada posisi terbuka", out)
        self.assertNotIn("SISA POSISI", out)

    def test_buy_settled_invalid_fills_unverified(self):
        # Skenario 2: BUY settled tapi data fill tidak valid (fee_asset
        # tak dikenal) -> fail-closed, JANGAN lanjut SELL; posisi TIDAK
        # TERVERIFIKASI, rc 2. SELL tidak pernah dicoba (1 order dibuat).
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "1000000000000000000", "weird")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("FAIL-CLOSED", out)
        self.assertIn("TIDAK TERVERIFIKASI", out)
        self.assertIn("SISA POSISI: TIDAK TERVERIFIKASI", out)
        self.assertEqual(fake.n_orders, 1)  # SELL tidak pernah dicoba

    def test_final_verdict_incomplete_volume_metric_local_ok(self):
        # Metrik volume server tidak lengkap (5 dari 720 jam hilang) dan
        # hitungan bot sudah sampai target, tapi angka server belum
        # mengonfirmasi: JANGAN klaim "BELUM LAYAK" — nilai sebenarnya
        # mungkin sudah di atas target -> TIDAK BISA DINILAI.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="0", aop_30d="0")
        fake.volume_quality = ("incomplete_history", 5)
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI — metrik volume server tidak lengkap", out)
        self.assertIn("5 dari 720 jam hilang", out)

    def test_final_verdict_unknown_quality_local_ok(self):
        # Kualitas metrik None (server tidak memberi bukti kelengkapan):
        # BUKAN lengkap — hitungan bot sudah sampai target tapi angka
        # server belum mengonfirmasi -> TIDAK BISA DINILAI, bukan BELUM
        # LAYAK. (Celah lama: quality_incomplete(None) == False.)
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="0", aop_30d="0")
        fake.volume_quality = None
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI — metrik volume server tidak memberi bukti kelengkapan", out)

    def test_final_verdict_invalid_hours_treated_unknown(self):
        # incomplete_hours di luar 0..720 (999) -> data tidak valid ->
        # perlakukan sebagai tidak diketahui -> TIDAK BISA DINILAI.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="0", aop_30d="0")
        fake.volume_quality = ("incomplete_history", 999)
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI — metrik volume server tidak memberi bukti kelengkapan", out)
        self.assertNotIn("999 dari 720", out)

    def test_final_verdict_unknown_status_treated_unknown(self):
        # Status kualitas tak dikenal ("weird") -> BUKAN lower bound yang
        # diketahui -> unknown -> TIDAK BISA DINILAI, dengan catatan
        # statusnya tidak dikenal.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="0", aop_30d="0")
        fake.volume_quality = ("weird", 0)
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("TIDAK BISA DINILAI — metrik volume server berstatus weird (tidak dikenal", out)

    def test_unknown_quality_above_target_no_early_exit(self):
        # Celah 1 (plan): angka server di atas target TAPI kualitasnya
        # unknown -> JANGAN klaim "sudah tercapai" dan keluar. Fail-closed:
        # rc 2 + peringatan, bukan return 0.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="15000", aop_30d="0")
        fake.volume_quality = None
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "10000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("kualitas metriknya tidak terbukti", out)
        self.assertNotIn("Target volume sudah tercapai", out)
        self.assertNotIn("MENUNGGU KONFIRMASI SERVER", out)

    def test_unknown_quality_above_target_final_verdict(self):
        # Celah 1 (verdict): volume awal di bawah target, angka akhir
        # server di atas target TAPI kualitasnya unknown -> TIDAK BISA
        # DINILAI, bukan konfirmasi.
        fake = FakeClient(
            buy_fills=[trade("0.005", "100000", "0", "")],
            sell_fills=[trade("0.005", "100000", "0", "")],
            volume_30d="9000", aop_30d="0")
        fake.volume_quality = None
        fake.volume_sequence = ["9000", "11000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "500", "--tier", "1",
                   "--target-volume", "10000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        verdict_lines = [l for l in out.splitlines()
                         if l.startswith("Kelayakan VIP")]
        self.assertTrue(verdict_lines)
        self.assertIn("TIDAK BISA DINILAI", verdict_lines[-1])
        self.assertNotIn("MENUNGGU KONFIRMASI SERVER", out)
        self.assertNotIn("Target volume TERCAPAI (dikonfirmasi angka server)", out)

    def test_incomplete_history_below_target_local_short(self):
        # Celah 2 (contoh Vanilla): target $12.000, server $10.000
        # incomplete_history, hitungan lokal $11.000 (masih kurang) ->
        # JANGAN klaim BELUM LAYAK — volume sebenarnya mungkin sudah
        # di atas target. Syarat local_ok sudah dihapus dari cabang ini.
        fake = FakeClient(
            buy_fills=[trade("0.005", "100000", "0", "")],
            sell_fills=[trade("0.005", "100000", "0", "")],
            volume_30d="10000", aop_30d="0")
        fake.volume_quality = ("incomplete_history", 5)
        rc, out = run_main(
            fake, ["--live", "--leg", "500", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        verdict_lines = [l for l in out.splitlines()
                         if l.startswith("Kelayakan VIP")]
        self.assertTrue(verdict_lines)
        self.assertIn("TIDAK BISA DINILAI", verdict_lines[-1])
        self.assertIn("BELUM TERBUKTI (kualitas metrik tidak terbukti)",
                      verdict_lines[-1])

    def test_aop_unknown_volume_confirmed(self):
        # Ronde 6 (dok Polyester — MEMBALIKKAN "Celah 3" ronde 3): jalur
        # volume dan equity TERPISAH. Volume dikonfirmasi server
        # (complete, di atas target) -> verdict "MENUNGGU KONFIRMASI
        # SERVER" walau AOP di atas threshold dengan kualitas unknown.
        # Leg AOP yang belum terbukti TIDAK memblokir jalur volume.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="10000", aop_30d="60000")
        fake.aop_quality = None
        fake.volume_sequence = ["10000", "12000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("MENUNGGU KONFIRMASI SERVER", out)
        self.assertNotIn("TIDAK BISA DINILAI", out)

    def test_aop_unknown_volume_not_confirmed(self):
        # AOP di atas threshold dengan kualitas unknown DAN volume akhir
        # server masih di bawah target (jalur volume belum lolos) ->
        # verdict tetap "TIDAK BISA DINILAI": AOP mungkin sudah lolos,
        # tapi tidak ada bukti. (Ronde 6: cabang ini hanya tercapai
        # kalau jalur volume juga belum lolos.)
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="10000", aop_30d="60000")
        fake.aop_quality = None
        fake.volume_sequence = ["10000", "10000"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        verdict_lines = [l for l in out.splitlines()
                         if l.startswith("Kelayakan VIP")]
        self.assertTrue(verdict_lines)
        self.assertIn("TIDAK BISA DINILAI", verdict_lines[-1])
        self.assertIn("metrik AOP server tidak memberi bukti kelengkapan",
                      verdict_lines[-1])
        self.assertNotIn("MENUNGGU KONFIRMASI SERVER", out)

    def test_plan_verdict_volume_path_only(self):
        # Ronde 6: plan verdict — volume sudah di atas target (angka
        # server, kualitas lengkap), AOP 0 (jalur equity tidak lolos)
        # -> "LAYAK (menunggu evaluasi server)", bukan "BELUM LAYAK".
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")],
            volume_30d="12000", aop_30d="0")
        rc, out = run_main(
            fake, ["--leg", "1000", "--tier", "1", "--target-volume", "12000"])
        self.assertEqual(rc, 0)
        self.assertIn("Kelayakan VIP 1: volume OK | AOP BELUM -> "
                      "LAYAK (menunggu evaluasi server)", out)

    def test_plan_warns_incomplete_initial_metric(self):
        # Metrik awal price_unavailable (lower bound): fase rencana harus
        # memperingatkan bahwa sisa volume bisa overstate.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_quality = ("price_unavailable", 0)
        rc, out = run_main(
            fake, ["--leg", "1000", "--tier", "1", "--target-volume", "12000"])
        self.assertEqual(rc, 0)
        self.assertIn("[PERINGATAN]", out)
        self.assertIn("lower bound", out)

    def test_complete_metric_no_quality_note(self):
        # Metrik lengkap (bawaan fake): tidak ada catatan kualitas.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        rc, out = run_main(
            fake, ["--leg", "1000", "--tier", "1", "--target-volume", "12000"])
        self.assertEqual(rc, 0)
        self.assertNotIn("lower bound", out)
        self.assertNotIn("jam hilang", out)
        self.assertNotIn("tidak lengkap", out)

    def test_sell_settled_invalid_fills_unverified(self):
        # Skenario 3: SELL settled tapi data fill SELL tidak valid —
        # open_position_base masih estimasi sebelum SELL; posisi TIDAK
        # TERVERIFIKASI, rc 2.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "1000000000000000000", "weird")])
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("FAIL-CLOSED", out)
        self.assertIn("TIDAK TERVERIFIKASI", out)
        self.assertIn("SISA POSISI: TIDAK TERVERIFIKASI", out)
        self.assertEqual(fake.n_orders, 2)  # BUY + SELL sudah dikirim

    def test_ctrl_c_balance_contradiction_unverified(self):
        # Fill bot mencatat 0.01 BTC, tapi baca saldo saat pemulihan
        # mengembalikan 0 (tidak konsisten): jangan klaim "tidak ada
        # posisi" — laporkan TIDAK TERVERIFIKASI, rc 2.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [None, KeyboardInterrupt()]
        fake.balance_override_on_call = 4  # 1 rencana + 1 awal trip + 1 sesudah BUY + 1 pemulihan
        fake.balance_override_value = D("0")
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("TIDAK TERVERIFIKASI", out)
        self.assertIn("SISA POSISI: TIDAK TERVERIFIKASI", out)
        self.assertNotIn("tidak ada posisi terbuka", out)

    def test_ctrl_c_during_buy_no_position(self):
        # Ctrl+C saat BUY sedang menunggu: BUY belum settle, saldo live
        # tidak bertambah — tidak ada posisi; order BUY yang sedang
        # berjalan tetap dibatalkan saat shutdown.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.wait_side_effects = [KeyboardInterrupt()]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("tidak ada posisi terbuka", out)
        self.assertNotIn("SISA POSISI", out)
        self.assertEqual(len(fake.cancel_calls), 1)  # BUY dibatalkan

    def test_ctrl_c_after_completed_trip_no_position(self):
        # Ctrl+C di sleep setelah trip selesai penuh: tidak ada posisi.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        with patch("time.sleep", side_effect=KeyboardInterrupt):
            rc, out = run_main(
                fake, ["--live", "--leg", "1000", "--tier", "1",
                       "--target-volume", "12000",
                       "--max-trips", "1", "--sleep", "0"])
        self.assertEqual(rc, 0)
        self.assertNotIn("SISA POSISI", out)


class TestClientLifecycle(unittest.TestCase):
    def test_build_client_registers_close_on_exit(self):
        class FakePolyester:
            def __init__(self, **kw):
                self.closed = False
                self.kw = kw

            def get_version(self):
                return SimpleNamespace(version="0.93.12", environment="testnet")

            def close(self):
                self.closed = True

        registered = []
        with patch("atexit.register",
                   side_effect=lambda fn, *a: registered.append((fn, a))), \
             patch("polyester.Polyester", FakePolyester), \
             patch("polyester.POLYESTER_TESTNET_ENVIRONMENT",
                   SimpleNamespace(name="polyester-testnet",
                                   api_url="https://api.testnet.polyester.com")), \
             patch.dict(os.environ,
                        {"POLYESTER_API_KEY_ID": "ak_test",
                         "POLYESTER_API_PRIVATE_KEY": "ab12",
                         "POLYESTER_SUB_ACCOUNT_ID": ""}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                client, sub, vip_client = b.build_client()
        self.assertEqual(len(registered), 1)
        fn, args = registered[0]
        fn(*args)  # simulasi atexit: panggil handler yang terdaftar
        self.assertTrue(client.closed)
        self.assertIsNone(sub)  # mode Main Account
        self.assertIs(vip_client, client)  # mode Main: satu key untuk semua

    def test_build_client_sub_mode_requires_sub_key(self):
        # Mode Subaccount tanpa key Sub -> STOP sebelum client dibuat.
        with patch("atexit.register"), \
             patch("polyester.Polyester", MagicMock()), \
             patch("polyester.POLYESTER_TESTNET_ENVIRONMENT",
                   SimpleNamespace(name="polyester-testnet",
                                   api_url="https://api.testnet.polyester.com")), \
             patch.dict(os.environ,
                        {"POLYESTER_API_KEY_ID": "ak_test",
                         "POLYESTER_API_PRIVATE_KEY": "ab12",
                         "POLYESTER_SUB_ACCOUNT_ID": "sub-1"}):
            with self.assertRaises(SystemExit):
                b.build_client()

    def test_close_quietly_swallows_errors(self):
        bad = MagicMock()
        bad.close.side_effect = RuntimeError("boom")
        b._close_client_quietly(bad)  # tidak boleh raise


class TestDotEnvParser(unittest.TestCase):
    def test_load_env_file(self):
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                "# komentar\n"
                "POLYESTER_API_KEY_ID=ak_test123\n"
                "export POLYESTER_API_PRIVATE_KEY='ab12cd34'\n"
                'POLYESTER_SYMBOL="BTC-USDT"\n'
                "POLYESTER_LEG_NOTIONAL_USD=1000\n"
                "BARIS_TANPA_SAMA_DENGAN\n",
                encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                for k in ("POLYESTER_API_KEY_ID", "POLYESTER_API_PRIVATE_KEY",
                          "POLYESTER_SYMBOL", "POLYESTER_LEG_NOTIONAL_USD"):
                    os.environ.pop(k, None)
                # Env yang sudah ada tidak ditimpa.
                os.environ["POLYESTER_SYMBOL"] = "ETH-USDT"
                loaded = b.load_env_file(paths=[env_path])
                self.assertEqual(loaded, env_path)
                self.assertEqual(os.environ["POLYESTER_API_KEY_ID"], "ak_test123")
                self.assertEqual(os.environ["POLYESTER_API_PRIVATE_KEY"], "ab12cd34")
                self.assertEqual(os.environ["POLYESTER_SYMBOL"], "ETH-USDT")
                self.assertEqual(os.environ["POLYESTER_LEG_NOTIONAL_USD"], "1000")

    def test_load_env_file_missing(self):
        self.assertIsNone(b.load_env_file(paths=[Path("/tmp/tidak-ada-.env-xyz")]))


class TestMetricValidation(unittest.TestCase):
    def test_to_decimal_rejects_nan_infinity(self):
        # Jawaban pertanyaan audit: to_decimal MENOLAK NaN/Infinity
        # (dulu lolos mentah-mentah — NaN bikin semua perbandingan False,
        # Infinity lolos semua cek >=).
        for bad in ("NaN", "Infinity", "-Infinity", float("nan"),
                    float("inf"), Decimal("NaN"), Decimal("Infinity")):
            self.assertIsNone(b.to_decimal(bad), bad)
        # Negatif TETAP boleh di to_decimal: fee signed boleh negatif
        # (rebate). Yang menolak negatif adalah to_vip_metric.
        self.assertEqual(b.to_decimal("-5"), Decimal("-5"))
        self.assertEqual(b.to_decimal("100"), Decimal("100"))
        self.assertEqual(b.to_decimal("0"), Decimal("0"))
        self.assertIsNone(b.to_decimal(None))

    def test_to_vip_metric_rejects_negative_nan_inf(self):
        for bad in ("-5", "-0.01", "NaN", "Infinity", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                b.to_vip_metric(bad)
        self.assertEqual(b.to_vip_metric("0"), Decimal("0"))
        self.assertEqual(b.to_vip_metric("100"), Decimal("100"))
        self.assertEqual(b.to_vip_metric(Decimal("250.5")), Decimal("250.5"))

    def test_quality_state_malformed_inputs_unknown(self):
        # Bentuk data malformed tidak boleh melempar exception saat
        # unpacking — diperlakukan sebagai unknown (fail-closed).
        for bad in (("complete",), "complete", 123, ("complete", 0, "x"),
                    (None, 0), None, [], {}, 3.5):
            self.assertEqual(b.quality_state(bad), "unknown", repr(bad))
            self.assertFalse(b.quality_trusted(bad), repr(bad))
            self.assertFalse(b.quality_confirms(bad), repr(bad))
        # List 2 elemen yang valid tetap diterima (lenient).
        self.assertEqual(b.quality_state(["complete", 0]), "complete")
        self.assertEqual(b.quality_state(("complete", 0)), "complete")
        self.assertEqual(
            b.quality_state(("price_unavailable", 0)), "lower_bound")
        self.assertEqual(
            b.quality_state(("incomplete_history", 5)), "lower_bound")

    def test_quality_note_malformed_inputs_no_crash(self):
        for bad in ("complete", ("complete",), 123, None):
            note = b.quality_note(bad, "volume")
            self.assertIn("tidak memberi bukti kelengkapan", note)

    def test_main_negative_volume_stops_rc2(self):
        # Volume server negatif -> ValueError di get_vip_state ->
        # main STOP rc 2, bukan dihitung diam-diam.
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["-100", "-100"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("tidak masuk akal", out)

    def test_main_nan_volume_stops_rc2(self):
        fake = FakeClient(
            buy_fills=[trade("0.01", "100000", "0", "")],
            sell_fills=[trade("0.01", "100000", "0", "")])
        fake.volume_sequence = ["NaN", "NaN"]
        rc, out = run_main(
            fake, ["--live", "--leg", "1000", "--tier", "1",
                   "--target-volume", "12000",
                   "--max-trips", "10", "--sleep", "0"])
        self.assertEqual(rc, 2)
        self.assertIn("tidak masuk akal", out)


if __name__ == "__main__":
    unittest.main()
