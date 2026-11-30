#!/usr/bin/env python3
"""Polyester testnet — volume bot (naik tier VIP).

Strategi: round trip BUY market IOC -> tunggu settlement lengkap -> SELL
market IOC base NET. Volume VIP = nilai USD settled spot fills rolling
30 hari (Main + semua Subaccount digabung, per root account).

Ronde audit 2 (29 Nov, atas permintaan Vanilla) — yang diperbaiki:
1. FEE: fee_amount_e18 diskala 1e18 (OrderFeeTotal.amount pakai
   format_qty_scaled(e18, 18)); fee_is_rebate=True berarti fee itu
   KREDIT, tandanya dibalik (signed fee negatif). Net base BUY =
   gross - signed fee dalam base. Untuk SELL, residual dihitung dari
   gross yang terjual, bukan net.
2. SALDO: AssetBalance punya asset_id (int) + trading/funding/reserved/
   available sebagai string integer u128 diskala 1e18 (LEDGER_SCALE).
   Simbol didapat dari spot config (asset.ledger_id). BUKAN string
   desimal unit — kode lama yang membaca `row.asset` selalu dapat
   dict kosong.
3. ENVIRONMENT: objek environment SDK dicek (name + api_url) SEBELUM
   client dibuat, lalu server dicek lewat get_version().environment —
   keduanya harus testnet, kalau tidak bot menolak jalan.
4. ERROR: create/wait yang hasilnya tidak jelas dipulihkan dulu dengan
   membaca order lewat client_order_id (mutation_outcome_unknown +
   is_not_found). Kalau order tidak pernah diterima -> aman lanjut
   (BUY). Kalau hasilnya tetap tidak bisa dipastikan -> bot BERHENTI,
   jangan kirim order baru. SELL gagal setelah BUY sukses -> bot
   BERHENTI + laporkan sisa posisi, jangan BUY lagi.
5. MAIN ACCOUNT: saat berhenti hanya order bot sendiri (client order
   ID vol-...) yang dibatalkan, lalu diverifikasi lewat list_open —
   tidak ada order manual yang disentuh. Mode Subaccount tetap
   cancel-all (Subaccount memang milik bot).
6. ATURAN PAIR: status pair harus PAIR_STATUS_ENABLED; leg dicek
   terhadap minNotionalQuote + maxMarketNotionalQuote; kuantitas SELL
   dibulatkan KE BAWAH ke step size (floor) dan dicek terhadap
   minQtyBase sebelum dikirim.
7. SDK: semua pemanggilan dicocokkan dengan polyester-sdk==0.32.0
   (Polyester, get_version, vip.get_vip_status/list_vip_tiers,
   market_data.get_spot_config, balances.list, fees.get_spot_fee_rates,
   orders.create/get/wait_for_order_trades_complete/cancel/cancel_all/
   list_open, mutation_outcome_unknown, is_not_found).
8. VIP: threshold + fee rate SELALU dibaca dari server (list_vip_tiers
   + get_spot_fee_rates; fallback taker rate katalog tier berjalan).
   Tidak ada angka threshold/fee yang di-hardcode. AOP juga dicek
   sebagai jalur TERPISAH: tier lolos lewat volume ATAU rata-rata
   equity (AOP) 30 hari — salah satu cukup (dok resmi Polyester).
9. DRY RUN TERKUNCI: tanpa --live, bot hanya membaca + menampilkan
   rencana, tanpa order. DRY_RUN di .env DIABAIKAN — hanya --live yang
   mengaktifkan transaksi.

Ronde audit 3 (29 Nov, atas permintaan Vanilla) — yang diperbaiki:
1. FEE_ASSET: UserTrade.fee_asset adalah nama enum proto FeeAsset
   ('base' | 'quote' | ''), BUKAN simbol aset. Dipetakan ke aset pair
   yang sebenarnya sebelum dipakai; fee BUY dalam base dikurangi dari
   net yang akan dijual, rebate tetap diperhitungkan (signed fee).
2. AKUMULASI FEE: buy_fees + sell_fees dijumlah per aset (kode lama
   `{**buy_fees, **sell_fees}` menimpa fee BUY dengan fee SELL untuk
   aset yang sama).
3. PEMULIHAN: kalau create() sudah mengembalikan order_id, pemulihan
   membaca lewat OrderId itu — bukan lewat client_order_id. Not-found
   SEKALI bukan bukti tidak diterima: pencarian diulang 3x dengan jeda
   sebelum menyimpulkan.
4. BUY TIDAK DITERIMA: NotAdmittedError beruntun dibatasi (5x) lalu
   bot berhenti — tidak ada loop tanpa batas.
5. TARGET VOLUME: loop dikendalikan volume fill AKTUAL (volume_added),
   bukan jumlah round trip perkiraan; target tidak diklaim tercapai
   sebelum volume aktual memenuhi target.
6. AOP: kelayakan VIP ditampilkan eksplisit (volume DAN AOP); VIP
   tidak pernah dinyatakan tercapai hanya dari volume.
7. .ENV: parser .env bawaan Python (tanpa dependensi python-dotenv);
   dibaca dari samping script lalu working directory; env yang sudah
   ada tidak ditimpa.
8. SELL FEE: sisa posisi dihitung dari SALDO LIVE (available sesudah
   SELL dikurangi saldo base sebelum BUY), bukan cuma aritmetika fill.
   Aritmetika fill dipakai sebagai cross-check; kalau berbeda > dust,
   dilaporkan. (Asumsi lama "fee SELL dalam base mendebit saldo di luar
   kuantitas order" SALAH — lihat ronde 4.)

Ronde audit 4 (29 Nov, atas permintaan Vanilla) — yang diperbaiki:
1. FEE_ASSET FAIL-CLOSED: resolve_fee_asset() hanya menerima nilai
   enum yang terverifikasi dari SDK 0.32.0 ('base' | 'quote' | '').
   Nilai lain -> ValueError, proses BERHENTI (return 2), bukan dianggap
   simbol aset. Verifikasi dari paket terpasang: UserTrade.fee_asset
   bertipe str; Order._quote_used_scaled: fee 'base' "came out of the
   base received".
2. FEE SELL DALAM BASE TIDAK MUNGKIN: validasi proto OrderIntent
   (sell_fee_asset) mewajibkan SELL memakai QUOTE fee asset
   (fee_asset == 0 || == 1). fills_summary() menolak trade SELL dengan
   fee_asset 'base' (ValueError, fail-closed). FakeClient diperbaiki:
   SELL hanya mengeluarkan kuantitas order dari saldo base; fee SELL
   dipotong dari hasil quote. Tidak ada lagi saldo negatif hasil
   simulasi mekanisme yang tidak ada.
3. VOLUME + FEE BUY DICATAT SEGERA: begitu BUY settled, volume BUY
   dan fee BUY langsung masuk volume_added / fees_paid — walau SELL
   kemudian gagal. Volume SELL dicatat terpisah setelah SELL settled.
4. PAGINATION list_open: verify_no_own_open_orders() memeriksa SEMUA
   halaman sampai next_page_token habis (bukan 5 halaman pertama saja);
   token berulang atau halaman > 100 -> RuntimeError (fail-closed).
5. AOP AKHIR: laporan akhir membaca ulang get_vip_status() dan
   menampilkan AOP awal -> akhir (dan volume server akhir, kalau
   terbaca). Kelayakan VIP di laporan akhir memakai AOP akhir.

Ronde audit 5 (30 Nov, atas permintaan Vanilla) — yang diperbaiki:
1. DRY RUN TERKUNCI: hanya --live yang mengaktifkan transaksi.
   DRY_RUN di .env/environment DIABAIKAN (dulu DRY_RUN=0 mematikan
   dry-run). --live + --dry-run bersamaan -> --live menang + warning.
2. FEE ASSET FAIL-CLOSED (lanjutan): fee nonzero dengan fee_asset
   kosong TIDAK LAGI dialihkan ke "?" — ValueError, proses berhenti.
3. RESERVE FEE: asumsi reserve == taker DIHAPUS. Kalau fee rates
   tidak bisa dibaca dari server -> STOP (tanpa reserve rate, cek
   saldo BUY tidak bisa dipercaya).
4. VALIDASI FILL: trade dengan qty/price kosong atau tidak bisa
   dibaca -> ValueError (dulu dilewati diam-diam).
5. CANCEL_ALL SUBACCOUNT: pemeriksaan eksplisit dua lapis — saat
   startup Subaccount harus bersih dari order terbuka untuk pair ini,
   dan saat shutdown cancel_all hanya jalan kalau semua order terbuka
   untuk pair ini adalah milik bot; kalau ada order asing (atau daftar
   tidak bisa dibaca) -> batalkan hanya order bot + return 2.
6. LAPORAN VOLUME: volume_now = estimasi LOKAL (snapshot awal +
   fill bot), dilabeli jelas. Target hanya dinyatakan tercapai kalau
   angka AKHIR SERVER mengonfirmasinya; kalau hanya hitungan bot yang
   cukup -> "TERCAPAI menurut hitungan bot, BELUM dikonfirmasi server".
7. TARGET VOLUME: `args.target_volume or threshold` diganti None-check
   eksplisit (Decimal 0 itu falsy) + validasi: harus > 0, dan warning
   kalau di bawah threshold tier.

8. VERDICT AKHIR (patch 30 Nov, atas permintaan Vanilla — "VIP final
   verdict: Perlu patch"): verdict ronde 5 menghitung ulang kelayakan
   dari angka mentah dan tidak pernah membaca evaluasi tier server.
   Sekarang otoritasnya field tier di status VIP akhir: tier >= target
   -> "VIP N SUDAH TERCAPAI"; volume_tier ATAU aop_tier >= target ->
   "LAYAK (menunggu evaluasi server per-jam)"; angka server cukup tapi
   tier belum -> "MENUNGGU KONFIRMASI SERVER"; status akhir tidak
   terbaca -> "TIDAK BISA DINILAI" (jangan menebak dari hitungan bot).

9. VERDICT LANJUTAN (patch 30 Nov, atas permintaan Vanilla):
   - local_ok BUKAN dasar verdict "MENUNGGU KONFIRMASI SERVER": hanya
     angka server (server_confirms) yang boleh mendasarinya; hitungan
     bot saja -> "BELUM LAYAK". (Ronde 6: angka AOP server yang lolos
     juga boleh mendasari MENUNGGU — salah satu jalur cukup.)
   - AOP akhir yang tidak terbaca TIDAK diganti AOP awal: aop_ok hanya
     dari angka akhir; kalau AOP akhir tidak terbaca dan evaluasi tier
     AOP juga tidak memutuskan DAN jalur volume belum lolos ->
     "TIDAK BISA DINILAI — AOP akhir tidak terbaca", label AOP
     "TIDAK TERBACA". Kalau angka volume server sudah mengonfirmasi,
     verdictnya MENUNGGU KONFIRMASI SERVER (ronde 6).
   - PEMULIHAN POSISI (semua jalur abnormal, bukan cuma Ctrl+C):
     posisi terbuka dipulihkan dari saldo live (available base sekarang
     - base sebelum BUY trip ini) dan dilaporkan sebagai SISA POSISI —
     TAPI pemulihan baru jalan SETELAH finally membatalkan order yang
     sedang berjalan + memverifikasi tidak ada yang tersisa: selama
     SELL masih terbuka, kuantitasnya RESERVED dan available akan
     melaporkan posisi terlalu kecil. Pemicu: Ctrl+C, UnknownOutcomeError
     (hasil BUY tak pasti -> rc 2 walau saldo terverifikasi),
     fail-closed saat membaca data fill setelah BUY dikirim (posisi
     TIDAK TERVERIFIKASI + rc 2, saldo live hanya observasi), error
     beruntun. NotAdmitted TIDAK memicu (server tidak pernah menerima
     BUY). Kalau pembatalan/verifikasi/baca saldo gagal -> posisi TIDAK
     TERVERIFIKASI (bukan nol), dan rc 2 (flag position_unverified).
     BATASAN: rumus saldo-live mengasumsikan tidak ada aktivitas BTC
     lain selama bot berjalan — transaksi manual / bot lain akan
     tercampur; karena itu hasil live di-cross-check terhadap posisi
     menurut fill bot, selisih > dust dilaporkan + peringatan, dan
     kontradiksi (fill ada, saldo tidak bertambah) -> TIDAK TERVERIFIKASI.
     Order BUY/SELL yang sedang berjalan tetap dibatalkan saat shutdown
     (cid sudah didaftarkan sebelum call).

10. RACE CONDITION cancel_all Subaccount: pemeriksaan order asing
    sebelum cancel_all TIDAK menutup celah order lain yang masuk
    SETELAH pemeriksaan tetapi SEBELUM cancel_all dieksekusi. Karena
    itu Subaccount HARUS benar-benar khusus bot — tanpa aktivitas
    manual atau bot lain selama bot berjalan. Pengaman dua lapis
    (startup + shutdown) hanya menangkap order asing yang sudah ada
    saat diperiksa, bukan yang masuk di antaranya.

11. KUALITAS METRIK VIP (VIPStatus.settled_volume_quality /
    average_aop_quality): tiga konsep DIPISAH — 'complete' (angka dapat
    dipercaya), 'lower_bound' (price_unavailable / incomplete_history =
    angka adalah lower bound, nilai sebenarnya >= angka), 'unknown'
    (None / status kosong / status tak dikenal — tidak ada bukti angka
    itu lower bound yang valid). Hanya 'complete' yang dipercaya
    (quality_trusted); hanya 'complete' + 'lower_bound' yang boleh
    MENGONFIRMASI target (quality_confirms). 'unknown' TIDAK BOLEH
    dipakai untuk menyatakan tercapai MAUPUN belum tercapai.
    incomplete_hours divalidasi 0..720; di luar itu -> unknown.
    Konsekuensi verdict: (a) angka server >= target baru mengonfirmasi
    kalau kualitasnya complete/lower_bound; (b) metrik tidak terpercaya
    + angka server belum mengonfirmasi -> TIDAK BISA DINILAI, TANPA
    syarat local_ok (hitungan lokal yang kurang bukan bukti volume
    sebenarnya kurang); (c) leg AOP belum terbukti + metrik AOP tidak
    terpercaya -> TIDAK BISA DINILAI, TANPA syarat volume terkonfirmasi
    — TAPI cabang ini hanya tercapai kalau jalur volume juga belum
    lolos (ronde 6: urutan cabang mendahulukan jalur yang lolos).
    Label leg yang tidak terpercaya: "BELUM TERBUKTI".

Ronde audit 6 (1 Des — temuan dok resmi Polyester, bukan audit Vanilla):
volume dan equity (AOP) adalah DUA JALUR TERPISAH — tier lolos lewat
volume ATAU rata-rata equity 30 hari, salah satu cukup; yang lebih
tinggi yang menang (devnet.polyester.com/docs/user-docs/fees-and-vip/
vip-tiers + SDK reference client.vip). Verdict lama (DAN) SALAH: AOP
rendah / tidak terbaca tidak memblokir tier kalau jalur volume lolos,
begitu pun sebaliknya. Ini MEMBALIKKAN "Celah 3" ronde 3 (volume
terkonfirmasi + AOP unknown -> dulu "TIDAK BISA DINILAI", sekarang
"MENUNGGU KONFIRMASI SERVER"). Diperbaiki: plan verdict + verdict
akhir pakai ATAU; AOP tidak terbaca hanya memblokir kalau jalur volume
juga belum lolos; warning AOP ditulis ulang.

Keamanan / batasan:
- HANYA testnet (api.testnet.polyester.com). Verifikasi dua lapis (3).
- Mode akun (pilih satu):
  - **Subaccount (disarankan):** isi POLYESTER_SUB_ACCOUNT_ID. Bot jalan di
    Subaccount khusus; saat berhenti, cancel-all pair itu aman karena
    Subaccount memang milik bot sendiri.
  - **Main Account:** kosongkan POLYESTER_SUB_ACCOUNT_ID. Saat berhenti,
    bot HANYA membatalkan ordernya sendiri (berdasarkan client order ID
    `vol-...`), TIDAK cancel-all — supaya order manual lo tidak ikut
    ke-cancel. Volume tetap dihitung per root account (Main + semua
    Subaccount digabung), jadi volume yang kekumpul di Main tidak hilang
    saat nanti pindah ke Subaccount.
- API key dibaca dari environment / file .env — JANGAN pernah tulis key di
  dalam script atau di chat.
- Market IOC: tidak ada order yang mengendap di book. Saat berhenti
  (Ctrl+C / target tercapai / error), bot membatalkan ordernya sendiri
  (mode Main) atau cancel-all pair itu (mode Subaccount), lalu
  memverifikasi tidak ada order bot yang tersisa.
- Default dry-run: hanya cek status + tampilkan rencana, tanpa order.
  Hanya --live yang mematikan dry-run (DRY_RUN di .env diabaikan).

Setup (sekali saja, di browser)
-------------------------------
1. Buka https://testnet.polyester.com , connect, klaim dana testnet harian
   (butuh connect X / Discord). Dana masuk ke Main Account.
2. Buat API key di dashboard (API Keys): pilih "Generate in browser",
   simpan private key 64 hex (hanya tampil sekali) + Key ID (awalan ak_).
   Beri akses Spot Trading untuk pair yang dipakai + Balances.
   (Key Main Account; key Subaccount tidak bisa klaim daily reward.)
3. Salin .env.example ke .env, isi key. SUB_ACCOUNT_ID dikosongkan untuk
   mode Main Account; isi kalau nanti pindah ke Subaccount, lalu:
       pip install "polyester-sdk==0.32.0"
       python polyester_volume_bot.py --dry-run     # cek rencana dulu
       python polyester_volume_bot.py --live        # jalan beneran

Catatan: di VM gondrong ada quirk proxy — SDK gagal start kalau env
NO_PROXY berisi "[::1]" (httpx.InvalidURL: Invalid port ':1]').
Jalankan dengan `env -u NO_PROXY -u no_proxy python ...`.
Di PC Vanilla kemungkinan tidak berlaku.
"""

from __future__ import annotations

import argparse
import atexit
import os
import sys
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

# Skala ledger: saldo AssetBalance.* adalah string integer u128 yang
# diskala 1e18 (polyester.codecs.ledger_amounts.LEDGER_SCALE = 18).
LEDGER_SCALE = 18
SETTLE_TIMEOUT_S = 30.0
MAX_CONSECUTIVE_ERRORS = 5
MAX_CONSECUTIVE_NOT_ADMITTED = 5
RECOVERY_ATTEMPTS = 3
RECOVERY_RETRY_S = 1.0
TERMINAL_STATUSES = {"filled", "canceled", "cancelled", "rejected", "expired"}


class UnknownOutcomeError(Exception):
    """Hasil sebuah order tidak bisa dipastikan — bot HARUS berhenti."""


class NotAdmittedError(Exception):
    """Server tidak pernah menerima order — aman, tidak ada posisi baru."""


# ---------------------------------------------------------------------------
# .env — parser bawaan Python, tanpa dependensi python-dotenv
# ---------------------------------------------------------------------------

def load_env_file(paths=None):
    """Baca file .env (KEY=VALUE per baris) ke os.environ.

    Dukung komentar (#), prefix `export `, dan nilai ber-tanda-kutip.
    Cari .env di samping script dulu, lalu di working directory.
    Variabel yang sudah ada di environment TIDAK ditimpa.
    Return path .env yang dimuat, atau None kalau tidak ada yang terbaca.
    """
    if paths is None:
        candidates = []
        try:
            candidates.append(Path(__file__).resolve().parent / ".env")
        except NameError:  # pragma: no cover - __file__ selalu ada
            pass
        candidates.append(Path.cwd() / ".env")
    else:
        candidates = list(paths)
    seen = set()
    for path in candidates:
        path = Path(path)
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"[warn] .env tidak bisa dibaca ({path}: {exc})")
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
        return path
    return None


# ---------------------------------------------------------------------------
# Konversi angka
# ---------------------------------------------------------------------------

def to_decimal(value) -> Decimal | None:
    """Price / Quantity / str / Decimal / int -> Decimal (unit aset).

    Quantity dan Price punya .as_decimal() yang sudah memakai skala
    katalog yang benar; string polos dibaca sebagai unit desimal.

    NaN / Infinity SELALU ditolak (return None): keduanya bukan angka
    yang bisa dibandingkan — NaN membuat semua perbandingan False
    (diam-diam salah), Infinity lolos semua cek >= (konfirmasi palsu).
    Berlaku global, bukan cuma metrik VIP.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        result = value
    else:
        as_dec = getattr(value, "as_decimal", None)
        if callable(as_dec):
            try:
                result = Decimal(str(as_dec()))
            except Exception:  # noqa: BLE001
                return None
        elif isinstance(value, (int, float, str)):
            try:
                result = Decimal(str(value))
            except Exception:  # noqa: BLE001
                return None
        else:
            return None
    if not result.is_finite():
        return None
    return result


def to_vip_metric(value) -> Decimal:
    """Metrik VIP (volume 30 hari, AOP, threshold) harus angka hingga
    non-negatif. NaN/Infinity sudah ditolak to_decimal; negatif atau
    tak terbaca -> ValueError (fail-closed: angka tak masuk akal tidak
    boleh masuk ke perhitungan target).

    Negatif SENGAJA hanya ditolak di sini, bukan di to_decimal: fee
    signed BOLEH negatif (rebate).
    """
    result = to_decimal(value)
    if result is None or result < 0:
        raise ValueError(f"nilai metrik VIP tidak valid: {value!r}")
    return result


def to_vip_metric_or_none(value) -> Decimal | None:
    """Seperti to_vip_metric, tapi angka tak valid -> None (bukan raise).
    Dipakai HANYA untuk AOP: None sudah ditangani downstream sebagai
    'tidak terbaca' (aop_leg_unknown -> 'TIDAK BISA DINILAI — AOP akhir
    tidak terbaca'). Volume/threshold tetap raise — bot tidak bisa
    merencanakan trip dari angka volume yang tak valid."""
    try:
        return to_vip_metric(value)
    except ValueError:
        return None


def ledger_to_decimal(scaled) -> Decimal:
    """String integer u128 diskala 1e18 -> unit aset."""
    return Decimal(str(scaled)) / Decimal(10) ** LEDGER_SCALE


def floor_to_step(qty: Decimal, step: Decimal) -> Decimal:
    """Bulatkan kuantitas KE BAWAH ke kelipatan step size."""
    if step <= 0:
        return qty
    return (qty / step).to_integral_value(rounding=ROUND_FLOOR) * step


# ---------------------------------------------------------------------------
# Environment testnet — verifikasi dua lapis (objek SDK + server)
# ---------------------------------------------------------------------------

def verify_testnet_environment():
    from polyester import POLYESTER_TESTNET_ENVIRONMENT

    env = POLYESTER_TESTNET_ENVIRONMENT
    if env.name != "polyester-testnet" or env.api_url != "https://api.testnet.polyester.com":
        print("ERROR: objek environment SDK bukan testnet "
              f"(name={env.name!r}, api_url={env.api_url!r}). STOP.")
        sys.exit(2)
    return env


def verify_server_environment(client):
    version = client.get_version()
    if version.environment != "testnet":
        print(f"ERROR: server mengaku environment {version.environment!r}, "
              "bukan testnet. STOP.")
        sys.exit(2)
    print(f"API {version.version} | environment server: {version.environment} "
          "(testnet terverifikasi)")
    return version


def _close_client_quietly(client) -> None:
    """Tutup client Polyester saat proses berakhir (didaftarkan via atexit).

    Client sync menjalankan loop asyncio di thread latar; close()
    mematikan loop + transport dengan bersih. Tanpa ini proses tetap
    keluar (thread-nya daemon), tapi transport dimatikan mendadak.
    """
    try:
        client.close()
    except Exception:  # noqa: BLE001 — shutdown best-effort
        pass


def build_client():
    """Bangun client API. Kembalikan (trade_client, sub, vip_client).

    Scope key dibatasi server (terverifikasi live 1 Des 2026):
    - key scope Main (root) BISA baca status VIP + fee root, tapi TIDAK
      BISA baca saldo/fee Subaccount ("scoped to the root account and
      cannot read sub-accounts");
    - key scope Subaccount BISA baca saldo/fee + trading di Subaccount
      itu, tapi TIDAK BISA baca status VIP ("requires an API key scoped
      to the main account").
    Karena itu mode Subaccount butuh DUA key: Main untuk VIP, Sub untuk
    trading. Mode Main Account cukup satu key (Main) untuk keduanya.
    """
    from polyester import POLYESTER_TESTNET_ENVIRONMENT, Polyester

    env = verify_testnet_environment()
    key_id = os.environ.get("POLYESTER_API_KEY_ID", "").strip()
    privkey = os.environ.get("POLYESTER_API_PRIVATE_KEY", "").strip()
    sub = os.environ.get("POLYESTER_SUB_ACCOUNT_ID", "").strip() or None
    if not key_id or not privkey:
        print("ERROR: POLYESTER_API_KEY_ID / POLYESTER_API_PRIVATE_KEY belum diisi.")
        print("Isi di file .env (lihat .env.example) atau export di terminal.")
        sys.exit(2)
    if sub is None:
        print("MODE: Main Account (POLYESTER_SUB_ACCOUNT_ID kosong).")
        print("  Bot hanya membatalkan ordernya sendiri saat berhenti.")
        print("  Rencana lo: begitu VIP naik, pindah ke Subaccount — volume")
        print("  30 hari dihitung per root account, jadi tidak hilang.")
        vip_client = Polyester(
            environment=POLYESTER_TESTNET_ENVIRONMENT,
            api_key_id=key_id,
            api_private_key=privkey,
            default_sub_account_id=None,
        )
        # Tutup client di semua jalur keluar (return biasa, sys.exit,
        # Ctrl+C): atexit jalan saat interpreter berakhir, termasuk
        # lewat SystemExit.
        atexit.register(_close_client_quietly, vip_client)
        verify_server_environment(vip_client)
        return vip_client, None, vip_client
    sub_key_id = os.environ.get("POLYESTER_SUB_API_KEY_ID", "").strip()
    sub_privkey = os.environ.get("POLYESTER_SUB_API_PRIVATE_KEY", "").strip()
    if not sub_key_id or not sub_privkey:
        print("ERROR: mode Subaccount butuh DUA key (scope dibatasi server).")
        print("  POLYESTER_API_KEY_ID / PRIVATE_KEY = key scope Main (baca VIP).")
        print("  POLYESTER_SUB_API_KEY_ID / PRIVATE_KEY = key scope Subaccount")
        print("  (saldo + fee + trading di Subaccount). Isi di .env.")
        sys.exit(2)
    print(f"MODE: Subaccount {sub} (dua key: Main buat VIP, Sub buat trading).")
    vip_client = Polyester(
        environment=POLYESTER_TESTNET_ENVIRONMENT,
        api_key_id=key_id,
        api_private_key=privkey,
        default_sub_account_id=None,
    )
    trade_client = Polyester(
        environment=POLYESTER_TESTNET_ENVIRONMENT,
        api_key_id=sub_key_id,
        api_private_key=sub_privkey,
        default_sub_account_id=sub,
    )
    # Tutup client di semua jalur keluar (return biasa, sys.exit, Ctrl+C):
    # atexit jalan saat interpreter berakhir, termasuk lewat SystemExit.
    atexit.register(_close_client_quietly, vip_client)
    atexit.register(_close_client_quietly, trade_client)
    verify_server_environment(vip_client)
    return trade_client, sub, vip_client


# ---------------------------------------------------------------------------
# VIP — threshold + fee SELALU dari server, tidak ada angka hardcode
# ---------------------------------------------------------------------------

def get_vip_catalog(client):
    """Katalog tier VIP dari server: {tier: VIPTier}."""
    try:
        tiers = client.vip.list_vip_tiers()
        return {t.tier: t for t in tiers.tiers}
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: katalog tier VIP tidak bisa dibaca ({exc}) — "
              "threshold tidak bisa ditebak. STOP.")
        sys.exit(2)


def _metric_quality(q):
    """(status, incomplete_hours) dari VIPMetricQuality; None kalau server
    tidak memberi bukti kelengkapan ATAU datanya tidak valid.

    incomplete_hours harus 0..720 (720 bucket per 30 hari). Nilai di luar
    itu, atau bukan angka, berarti data server tidak konsisten -> perlakukan
    sebagai tidak diketahui (None), jangan laporkan angka menyesatkan.
    """
    if q is None:
        return None
    status = getattr(q, "status", "") or ""
    raw_hours = getattr(q, "incomplete_hours", 0) or 0
    if isinstance(raw_hours, bool):
        return None
    try:
        hours = int(raw_hours)
    except (TypeError, ValueError):
        return None
    if hours < 0 or hours > 720:
        return None
    return (status, hours)


# Status kualitas yang KARAKTERISTIKNYA diketahui: angka adalah lower
# bound (nilai sebenarnya >= angka yang dilaporkan).
LOWER_BOUND_STATUSES = ("price_unavailable", "incomplete_history")


def _quality_parts(quality):
    """(status, missing) kalau quality berupa tuple/list 2 elemen;
    (None, None) kalau bentuknya malformed — data aneh tidak boleh
    melempar exception saat unpacking, melainkan diperlakukan sebagai
    unknown (fail-closed)."""
    if isinstance(quality, (tuple, list)) and len(quality) == 2:
        return quality[0], quality[1]
    return None, None


def quality_state(quality) -> str:
    """'complete' | 'lower_bound' | 'unknown' — tiga konsep dipisah.

    - 'complete': angka dapat dipercaya (lengkap).
    - 'lower_bound': angka belum lengkap TAPI karakteristiknya diketahui
      (price_unavailable / incomplete_history) — nilai sebenarnya >=
      angka, jadi angka >= target tetap mengonfirmasi target.
    - 'unknown': None, status kosong, status tak dikenal, ATAU bentuk
      data malformed — tidak ada bukti bahwa angka tersebut lower bound
      yang valid. TIDAK BOLEH dipakai untuk menyatakan tercapai MAUPUN
      belum tercapai.
    """
    status, _missing = _quality_parts(quality)
    if status == "complete":
        return "complete"
    if status in LOWER_BOUND_STATUSES:
        return "lower_bound"
    return "unknown"


def quality_trusted(quality) -> bool:
    """True HANYA kalau metrik TERBUKTI lengkap."""
    return quality_state(quality) == "complete"


def quality_confirms(quality) -> bool:
    """True kalau angka metrik boleh dipakai untuk MENGONFIRMASI target:
    lengkap ATAU lower bound yang diketahui. Unknown TIDAK boleh."""
    return quality_state(quality) in ("complete", "lower_bound")


def quality_note(quality, name: str) -> str:
    """Catatan kelengkapan metrik VIP; '' hanya kalau TERBUKTI lengkap.

    - price_unavailable: semua jam ada, tapi sebagian kontribusi tanpa
      harga USD -> angka adalah LOWER BOUND (nilai sebenarnya >= angka).
    - incomplete_history: sebagian jam hilang -> angka undercount.
    - unknown (None / status kosong / status tak dikenal / bentuk data
      malformed): server tidak memberi bukti kelengkapan — angka belum
      bisa dipastikan lengkap ATAU lower bound.
    Angka yang tidak lengkap ATAU tidak diketahui TIDAK BOLEH dipakai
    seolah-olah pasti: target yang "belum tercapai" menurut angka itu
    mungkin sudah tercapai, dan angka yang "sudah di atas target" belum
    tentu mengonfirmasi apa-apa.
    """
    status, missing = _quality_parts(quality)
    if status is None or not status:
        return (f"metrik {name} server tidak memberi bukti kelengkapan "
                "(status tidak diketahui — angka belum bisa dipastikan lengkap)")
    if status == "complete":
        return ""
    if status == "price_unavailable":
        return (f"metrik {name} server tidak lengkap (sebagian kontribusi "
                "tanpa harga USD — angka adalah lower bound, nilai "
                "sebenarnya bisa lebih besar)")
    if status == "incomplete_history":
        return (f"metrik {name} server tidak lengkap ({missing} dari 720 "
                "jam hilang — angka undercount, nilai sebenarnya bisa "
                "lebih besar)")
    return (f"metrik {name} server berstatus {status} (tidak dikenal — "
            "kelengkapan belum bisa dipastikan)")


def get_vip_state(client):
    s = client.vip.get_vip_status()
    nxt = s.next_tier_thresholds
    return {
        "tier": s.tier,
        "volume_tier": s.volume_tier,
        "aop_tier": s.aop_tier,
        "volume_30d": to_vip_metric(s.settled_volume_30d_usd),
        "aop_30d": to_vip_metric_or_none(s.average_aop_30d_usd),
        "volume_quality": _metric_quality(
            getattr(s, "settled_volume_quality", None)),
        "aop_quality": _metric_quality(
            getattr(s, "average_aop_quality", None)),
        "next_tier": nxt.tier if nxt is not None else None,
        "next_volume_threshold": to_vip_metric(nxt.volume_threshold_usd) if nxt is not None else None,
        "next_aop_threshold": to_vip_metric(nxt.aop_threshold_usd) if nxt is not None else None,
        "metrics_as_of": getattr(s, "metrics_as_of", None),
    }


def _fee_row_verified(row, symbol, catalog, current_tier, scope_label):
    """Cek baris fee server terhadap katalog tier — bukan asumsi.

    Fee rate ditentukan tier VIP (per root account), jadi baris fee scope
    Main dan scope Subaccount untuk tier yang sama HARUS sama. Syarat:
    vip_tier baris == tier akun sekarang, dan taker baris == taker
    katalog untuk tier itu. Kalau tidak cocok -> baris jangan dipakai.
    """
    if row is None or getattr(row, "symbol", None) != symbol:
        return False
    tier = getattr(row, "vip_tier", None)
    if tier != current_tier:
        print(f"[warn] fee rates {scope_label}: vip_tier baris {tier} "
              f"beda dengan tier akun {current_tier} — tidak dipakai.")
        return False
    tier_row = catalog.get(tier)
    if tier_row is None:
        print(f"[warn] fee rates {scope_label}: tier {tier} tidak ada "
              "di katalog — tidak dipakai.")
        return False
    taker = to_decimal(getattr(row, "taker_fee_rate_percent", None))
    expected = to_decimal(getattr(tier_row, "taker_fee_rate_percent", None))
    if taker is None or expected is None or taker != expected:
        print(f"[warn] fee rates {scope_label}: taker {taker}% beda dengan "
              f"katalog tier {tier} ({expected}%) — tidak dipakai.")
        return False
    return True


def get_fee_rates(trade_client, vip_client, symbol: str, sub, catalog, current_tier):
    """Fee rate efektif per simbol (taker + reserve). None kalau gagal.

    Coba dulu lewat key Sub (scope Subaccount). Kalau key itu tidak bisa
    (mis. key Main yang tidak boleh baca Subaccount), coba lewat key Main
    scope root (account="main"). Fee ditentukan tier VIP per root
    account, jadi baris root untuk tier yang sama HARUS sama dengan baris
    Sub — keduanya dicek terhadap katalog tier sebelum dipakai. Bukan
    asumsi: kalau tidak ada baris yang lolos cek, kembalikan None.
    """
    attempts = [
        ("Subaccount",
         lambda: trade_client.fees.get_spot_fee_rates(sub_account_id=sub)),
        ("Main",
         lambda: vip_client.fees.get_spot_fee_rates(account="main")),
    ]
    for scope_label, call in attempts:
        try:
            rates = call()
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] fee rates {scope_label} tidak bisa dibaca: {exc}")
            continue
        for row in rates.fee_rates:
            if row.symbol == symbol:
                if _fee_row_verified(row, symbol, catalog, current_tier,
                                     scope_label):
                    print(f"[info] fee rates dipakai dari scope {scope_label}.")
                    return row
                break
        else:
            print(f"[warn] fee rates {scope_label}: {symbol} tidak ada "
                  "di jawaban server.")
    return None


# ---------------------------------------------------------------------------
# Spot config: asset_id -> simbol, aturan pair
# ---------------------------------------------------------------------------

def find_raw(node, symbol: str):
    if isinstance(node, dict):
        if node.get("symbol") == symbol:
            return node
        for value in node.values():
            found = find_raw(value, symbol)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = find_raw(item, symbol)
            if found is not None:
                return found
    return None


@dataclass
class PairRules:
    symbol: str
    symbol_id: int
    base_asset: str
    quote_asset: str
    status: str
    min_notional: Decimal
    max_market_notional: Decimal
    max_order_notional: Decimal
    tick_size: Decimal
    step_size: Decimal
    min_qty_base: Decimal
    max_open_orders_per_pair: int


def load_spot_config(client, symbol: str):
    """Baca spot config sekali: peta asset_id, aturan pair, status pair."""
    cfg = client.market_data.get_spot_config()
    asset_by_ledger_id = {a.ledger_id: a.asset for a in cfg.assets}
    raw = find_raw(cfg.raw or {}, symbol)
    if raw is None:
        print(f"ERROR: pair {symbol} tidak ketemu di spot config. STOP.")
        sys.exit(2)
    limits = next((x for x in cfg.pair_order_limits if x.symbol == symbol), None)
    if limits is None:
        print(f"ERROR: pair {symbol} tidak punya pair_order_limits. STOP.")
        sys.exit(2)
    status = raw.get("status", "?")
    if status != "PAIR_STATUS_ENABLED":
        print(f"ERROR: pair {symbol} status {status} — bukan "
              "PAIR_STATUS_ENABLED; market order tidak bisa jalan. STOP.")
        sys.exit(2)
    pair = raw.get("pair", {}) or {}
    # Bentuk API 0.93.12: field pair ada di top-level node; bentuk lama:
    # di sub-objek "pair". Baca top-level dulu, fallback ke sub-objek.
    def _pair_field(key):
        value = raw.get(key)
        return value if value is not None else pair.get(key)
    base_asset, quote_asset = symbol.split("-", 1)
    rules = PairRules(
        symbol=symbol,
        symbol_id=int(raw.get("symbolId", limits.symbol_id or 0)),
        base_asset=base_asset,
        quote_asset=quote_asset,
        status=status,
        min_notional=to_decimal(_pair_field("minNotionalQuote")),
        max_market_notional=to_decimal(limits.max_market_notional_quote),
        max_order_notional=to_decimal(limits.max_order_notional_quote),
        tick_size=to_decimal(_pair_field("tickSize")),
        step_size=to_decimal(_pair_field("stepSize")),
        min_qty_base=to_decimal(_pair_field("minQtyBase")),
        max_open_orders_per_pair=int(limits.max_open_orders_per_pair or 0),
    )
    missing = [f for f in ("min_notional", "max_market_notional", "max_order_notional",
                           "tick_size", "step_size", "min_qty_base")
               if getattr(rules, f) is None]
    if missing:
        print(f"ERROR: aturan pair {symbol} tidak lengkap di server "
              f"({', '.join(missing)} kosong). STOP.")
        sys.exit(2)
    return cfg, asset_by_ledger_id, rules


# ---------------------------------------------------------------------------
# Saldo — dari asset_id + skala ledger 1e18
# ---------------------------------------------------------------------------

def get_balances(client, sub, asset_by_ledger_id):
    """Saldo per simbol: {simbol: {trading, funding, reserved, available}}.

    balances.list membaca PolyEngine Ledger (Trading + Funding akun ini).
    `available` = Trading available (bisa dipakai order baru).
    AssetBalance.trading/funding/reserved/available adalah string integer
    u128 diskala 1e18 — WAJIB dibagi 1e18, bukan dibaca sebagai unit.
    """
    rows = client.balances.list(sub_account_id=sub)
    out = {}
    for row in rows.balances:
        symbol = asset_by_ledger_id.get(row.asset_id, f"asset:{row.asset_id}")
        out[symbol] = {
            "trading": ledger_to_decimal(row.trading),
            "funding": ledger_to_decimal(row.funding),
            "reserved": ledger_to_decimal(row.reserved),
            "available": ledger_to_decimal(row.available),
        }
    return out


# ---------------------------------------------------------------------------
# Order: fills, fee (dengan rebate), settlement, pemulihan hasil tak jelas
# ---------------------------------------------------------------------------

def resolve_fee_asset(raw, base_asset: str, quote_asset: str) -> str | None:
    """Petakan nilai fee_asset trade ke aset sebenarnya — FAIL-CLOSED.

    UserTrade.fee_asset adalah nama enum proto FeeAsset ('base' | 'quote'
    | ''), BUKAN simbol aset ('BTC'/'USDT'). Hanya ketiga nilai itu yang
    terverifikasi dari SDK 0.32.0 yang terpasang. Nilai lain (mis. simbol
    aset, angka, atau enum baru) -> ValueError: proses BERHENTI, jangan
    ditebak jadi simbol aset.
    """
    if raw is None or raw == "":
        return None
    if raw == "base":
        return base_asset
    if raw == "quote":
        return quote_asset
    raise ValueError(
        f"fee_asset tidak dikenal: {raw!r} — hanya 'base'/'quote'/'' yang "
        "diverifikasi dari polyester-sdk==0.32.0; proses dihentikan "
        "(fail-closed).")


def add_fees(total: dict[str, Decimal], new: dict[str, Decimal]) -> None:
    """Jumlahkan fee per aset (BUY + SELL). Jangan menimpa: dict merge
    `{**buy_fees, **sell_fees}` menghilangkan fee BUY untuk aset yang
    sama dengan fee SELL."""
    for asset, amount in new.items():
        total[asset] = total.get(asset, Decimal("0")) + amount


def fills_summary(fills, base_asset: str, quote_asset: str, side: str | None = None):
    """Ringkasan fills: (notional_quote, gross_base, net_base, fees).

    - fee_amount_e18 diskala 1e18 (OrderFeeTotal.amount pakai
      format_qty_scaled(e18, 18)).
    - fee_is_rebate=True berarti fee itu KREDIT: signed fee = -amount.
    - fee_asset dipetakan dulu ke aset sebenarnya (resolve_fee_asset);
      nilai tak dikenal -> ValueError (fail-closed). Fee nonzero dengan
      fee_asset kosong -> ValueError (tidak dialihkan ke "?").
    - qty/price kosong atau tidak bisa dibaca -> ValueError (fill tidak
      boleh dilewati diam-diam).
    - net_base (untuk BUY) = gross - signed fee dalam base. Kalau fee
      berupa rebate, net_base LEBIH BESAR dari gross.
    - Untuk SELL, yang dipakai adalah gross (base yang benar-benar
      keluar dari akun), bukan net.
    - SELL dengan fee_asset 'base' DITOLAK: validasi proto OrderIntent
      (sell_fee_asset) mewajibkan SELL memakai QUOTE fee asset
      (fee_asset == 0 || == 1) — fee SELL dalam base tidak mungkin
      terjadi; kalau server mengirimnya, ada yang salah besar.
    """
    notional = Decimal("0")
    gross = Decimal("0")
    fees: dict[str, Decimal] = {}
    for trade in fills:
        try:
            qty = to_decimal(trade.qty)
            price = to_decimal(trade.price)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"trade tidak bisa dibaca (qty/price): {exc} — data fill "
                "tidak bisa dipercaya; proses dihentikan (fail-closed).") from exc
        if qty is None or price is None:
            raise ValueError(
                f"trade dengan qty/price kosong "
                f"(qty={getattr(trade, 'qty', None)!r}, "
                f"price={getattr(trade, 'price', None)!r}) — fill tidak "
                "boleh dilewati diam-diam; proses dihentikan (fail-closed).")
        notional += qty * price
        gross += qty
        raw_fee = Decimal(str(trade.fee_amount_e18 or "0")) / Decimal(10) ** LEDGER_SCALE
        if raw_fee == 0:
            continue
        if side == "sell" and getattr(trade, "fee_asset", None) == "base":
            raise ValueError(
                "trade SELL dengan fee_asset 'base' — tidak mungkin: "
                "validasi proto OrderIntent mewajibkan SELL memakai QUOTE "
                "fee asset. Proses dihentikan (fail-closed).")
        signed_fee = -raw_fee if getattr(trade, "fee_is_rebate", False) else raw_fee
        asset = resolve_fee_asset(getattr(trade, "fee_asset", None),
                                  base_asset, quote_asset)
        if asset is None:
            raise ValueError(
                f"trade dengan fee {raw_fee} tapi fee_asset kosong — fee "
                "tidak bisa dialokasikan ke base/quote; proses dihentikan "
                "(fail-closed).")
        fees[asset] = fees.get(asset, Decimal("0")) + signed_fee
    net_base = gross - fees.get(base_asset, Decimal("0"))
    return notional, gross, net_base, fees


def place_market_buy(client, symbol: str, sub, notional: Decimal, cid: str):
    """BUY market IOC dengan client order id yang diberikan pemanggil.

    CID dibuat DI LUAR fungsi ini supaya pemulihan (recovery) dan
    pembatalan saat shutdown memakai ID yang sama persis.
    """
    return client.orders.create(
        symbol=symbol,
        side="buy",
        order_type="market",
        max_quote_debit=str(notional),
        sub_account_id=sub,
        client_order_id=cid,
    )


def place_market_sell(client, symbol: str, sub, base_qty: Decimal, cid: str):
    """SELL market IOC dengan client order id yang diberikan pemanggil."""
    return client.orders.create(
        symbol=symbol,
        side="sell",
        order_type="market",
        qty=str(base_qty),
        sub_account_id=sub,
        client_order_id=cid,
    )


def settle_order(client, order_id: str, sub):
    """Tunggu order terminal + semua trade tercatat. Raise UnknownOutcomeError."""
    from polyester.models.order_key import OrderId

    try:
        return client.orders.wait_for_order_trades_complete(
            key=OrderId(order_id),
            sub_account_id=sub,
            timeout=SETTLE_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001
        raise UnknownOutcomeError(
            f"order {order_id} belum terkonfirmasi selesai: {exc}") from exc


def get_by_order_id(client, order_id: str, sub):
    """Baca order lewat OrderId (dipakai kalau create sudah mengembalikan
    order_id — order itu PASTI diterima server)."""
    from polyester.models.order_key import OrderId

    return client.orders.get(
        key=OrderId(order_id),
        sub_account_id=sub,
        include_execution_history=True,
    )


def get_by_client_id(client, cid: str, sub):
    """Baca order lewat client order id. Return None kalau server bilang
    not found (belum/tidak diterima); error lain dilempar ke pemanggil
    supaya bisa dicoba ulang."""
    from polyester import is_not_found
    from polyester.models.order_key import ClientOrderId

    try:
        return client.orders.get(
            key=ClientOrderId(cid),
            sub_account_id=sub,
            include_execution_history=True,
        )
    except Exception as exc:  # noqa: BLE001
        if is_not_found(exc):
            return None
        raise


def recover_order(client, lookup, sub, side_label: str, *, not_admitted_ok: bool):
    """Pulihkan hasil order yang tidak jelas.

    `lookup` mengembalikan GetOrderResult atau None (belum ketemu).
    Not-found SEKALI bukan bukti tidak diterima: pencarian diulang
    RECOVERY_ATTEMPTS kali dengan jeda RECOVERY_RETRY_S sebelum
    menyimpulkan apa pun.
    - Kalau order ketemu dan terminal + executions_complete: pakai
      fills-nya. Kalau masih working: tunggu sekali lagi.
    - Kalau setelah semua percobaan tetap tidak ketemu:
      - not_admitted_ok=True (create tidak mengembalikan order_id):
        NotAdmittedError — server tidak pernah menerima order.
      - not_admitted_ok=False (create SUDAH mengembalikan order_id):
        UnknownOutcomeError — order pasti diterima, cuma tidak bisa
        dibaca; bot HARUS berhenti, jangan kirim order baru.
    """
    last_error: Exception | None = None
    last_not_found = False
    for _attempt in range(RECOVERY_ATTEMPTS):
        try:
            state = lookup()
        except Exception as exc:  # noqa: BLE001
            from polyester import is_not_found

            last_error = exc
            last_not_found = is_not_found(exc)
            time.sleep(RECOVERY_RETRY_S)
            continue
        if state is None:
            last_error = None
            last_not_found = True
            time.sleep(RECOVERY_RETRY_S)
            continue
        order = state.order
        if order is None:
            raise UnknownOutcomeError(
                f"{side_label}: order ada di server tapi datanya tidak terbaca.")
        if order.status in TERMINAL_STATUSES:
            if state.executions_complete:
                return state, state.trades
            settled = settle_order(client, order.order_id, sub)
            return settled, settled.trades
        # Masih working: tunggu sekali lagi, lalu menyerah.
        settled = settle_order(client, order.order_id, sub)
        return settled, settled.trades
    if not_admitted_ok and last_not_found:
        raise NotAdmittedError(
            f"{side_label}: tidak ditemukan di server setelah "
            f"{RECOVERY_ATTEMPTS}x percobaan (tidak diterima).")
    raise UnknownOutcomeError(
        f"{side_label}: tidak bisa dipastikan setelah {RECOVERY_ATTEMPTS}x "
        f"percobaan ({last_error}).")


def run_order_with_recovery(client, create_fn, cid: str, sub, side_label: str):
    """Create + tunggu settlement, dengan pemulihan hasil tak jelas.

    Return (GetOrderResult, fills).
    - NotAdmittedError: server tidak pernah menerima order -> aman.
    - UnknownOutcomeError: hasil tidak bisa dipastikan -> bot HARUS
      berhenti, jangan kirim order baru.
    """
    from polyester import mutation_outcome_unknown

    try:
        result = create_fn()
    except Exception as exc:  # noqa: BLE001
        if mutation_outcome_unknown(exc):
            # Create tidak mengembalikan order_id: cari lewat client id.
            return recover_order(
                client, lambda: get_by_client_id(client, cid, sub),
                sub, side_label, not_admitted_ok=True)
        raise
    try:
        settled = settle_order(client, result.order_id, sub)
        return settled, settled.trades
    except UnknownOutcomeError:
        # Create SUDAH mengembalikan order_id: pulihkan lewat ID itu.
        # Jangan menyimpulkan dari pencarian client order id.
        return recover_order(
            client, lambda: get_by_order_id(client, result.order_id, sub),
            sub, side_label, not_admitted_ok=False)


# ---------------------------------------------------------------------------
# Shutdown: batalkan order bot, verifikasi tidak ada yang tersisa
# ---------------------------------------------------------------------------

def cancel_all_for_pair(client, symbol: str, sub) -> None:
    try:
        client.orders.cancel_all(symbol=symbol, sub_account_id=sub)
    except Exception as exc:  # noqa: BLE001 — shutdown best-effort
        print(f"[warn] cancel-all gagal: {exc}")


def cancel_own_orders(client, client_order_ids: list[str], sub) -> None:
    """Batalkan hanya order bot sendiri (mode Main Account).

    Cancel-all berbahaya di Main Account karena ikut membatalkan order
    manual. Market IOC normalnya tidak mengendap, jadi ini hanya pengaman
    kalau ada sisa order yang masih working.
    """
    from polyester.models.order_key import ClientOrderId

    for cid in client_order_ids:
        try:
            result = client.orders.cancel(key=ClientOrderId(cid),
                                          sub_account_id=sub)
            print(f"[shutdown] cancel {cid}: {result.status}")
        except Exception as exc:  # noqa: BLE001 — shutdown best-effort
            print(f"[warn] cancel {cid} gagal: {exc}")


MAX_OPEN_ORDER_PAGES = 100


def list_open_all_orders(client, sub):
    """Semua open order (semua halaman) untuk akun ini.

    Memeriksa SEMUA halaman sampai next_page_token habis. Token yang
    berulang atau halaman yang tidak habis-habis -> RuntimeError
    (fail-closed): daftar tidak bisa dipercaya, jangan laporkan
    "tidak ada order tersisa" kalau belum memeriksa semuanya.
    """
    orders = []
    token = None
    seen_tokens: set[str] = set()
    for _page in range(MAX_OPEN_ORDER_PAGES):
        page = client.orders.list_open(sub_account_id=sub, page_token=token)
        orders.extend(page.orders)
        token = getattr(page, "next_page_token", None) or None
        if not token:
            return orders
        if token in seen_tokens:
            raise RuntimeError(
                f"list_open mengembalikan page_token berulang ({token!r}) — "
                "daftar order terbuka tidak bisa dipercaya.")
        seen_tokens.add(token)
    raise RuntimeError(
        f"list_open tidak habis setelah {MAX_OPEN_ORDER_PAGES} halaman — "
        "daftar order terbuka tidak bisa dipercaya.")


def verify_no_own_open_orders(client, client_order_ids: list[str], sub):
    """Cek lewat list_open: adakah order bot yang masih working?
    Return daftar (client_order_id, status) yang masih terbuka."""
    remaining = []
    for order in list_open_all_orders(client, sub):
        if (order.client_order_id in client_order_ids
                and order.status not in TERMINAL_STATUSES):
            remaining.append((order.client_order_id, order.status))
    return remaining


def foreign_open_orders_for_pair(orders, symbol_id: int, own_ids: set[str]):
    """Order terbuka untuk pair ini yang BUKAN dari bot.

    Dipakai pengaman cancel_all di mode Subaccount. Order tanpa
    symbol_id diperlakukan sebagai milik pair ini (konservatif: lebih
    baik membatalkan cancel_all daripada membatalkan order orang).
    """
    foreign = []
    for order in orders:
        if order.status in TERMINAL_STATUSES:
            continue
        sid = getattr(order, "symbol_id", None)
        if sid is not None and sid != symbol_id:
            continue
        if order.client_order_id in own_ids:
            continue
        foreign.append(order)
    return foreign


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Polyester testnet volume bot")
    ap.add_argument("--symbol", default=os.environ.get("POLYESTER_SYMBOL", "BTC-USDT"))
    ap.add_argument("--leg", type=Decimal, default=None,
                    help="notional USD per kaki BUY (default dari env LEG_NOTIONAL_USD)")
    ap.add_argument("--tier", type=int, default=None,
                    help="tier VIP target (default dari env TARGET_TIER)")
    ap.add_argument("--target-volume", type=Decimal, default=None,
                    help="target volume USD (default: threshold tier dari server)")
    ap.add_argument("--max-trips", type=int,
                    default=int(os.environ.get("MAX_ROUND_TRIPS", "200")))
    ap.add_argument("--sleep", type=float,
                    default=float(os.environ.get("SLEEP_SECONDS", "2")))
    ap.add_argument("--dry-run", action="store_true",
                    default=True,
                    help="hanya tampilkan rencana (BAWAAN: aktif; hanya "
                         "--live yang mengaktifkan transaksi)")
    ap.add_argument("--live", action="store_true",
                    help="jalan beneran (satu-satunya cara mematikan dry-run)")
    args = ap.parse_args(argv)
    if args.live:
        # --live dan --dry-run bersamaan: --live menang, tapi beri tahu
        # (jangan diam-diam menjalankan transaksi).
        raw_argv = argv if argv is not None else sys.argv[1:]
        if "--dry-run" in raw_argv:
            print("[warn] --live dan --dry-run sama-sama diberikan — "
                  "--live menang, bot jalan beneran.")
        args.dry_run = False
    # DRY_RUN di environment/.env SENGAJA tidak dibaca: dry-run hanya
    # bisa dimatikan lewat --live di baris perintah. DRY_RUN=0 di .env
    # tidak boleh mengaktifkan transaksi.
    if args.leg is None:
        args.leg = Decimal(os.environ.get("LEG_NOTIONAL_USD", "1000"))
    if args.tier is None:
        args.tier = int(os.environ.get("TARGET_TIER", "1"))
    return args


def main(argv=None) -> int:
    env_path = load_env_file()
    if env_path is not None:
        print(f"[info] .env dimuat dari {env_path}")
    args = parse_args(argv)
    if os.environ.get("DRY_RUN") is not None:
        print("[info] DRY_RUN di environment/.env DIABAIKAN — hanya --live "
              "yang mengaktifkan transaksi.")
    symbol = args.symbol
    leg = args.leg
    target_tier = args.tier
    dry_run = args.dry_run
    tag = time.strftime("%H%M%S")

    client, sub, vip_client = build_client()

    # --- VIP: katalog + status, semua dari server (key Main) ---
    catalog = get_vip_catalog(vip_client)
    if target_tier not in catalog:
        print(f"ERROR: tier VIP {target_tier} tidak ada di katalog server "
              f"(tier yang ada: {sorted(catalog)}). STOP.")
        return 2
    target_row = catalog[target_tier]
    try:
        vip = get_vip_state(vip_client)
        # Threshold katalog juga metrik VIP: NaN/Infinity/negatif ->
        # ValueError (fail-closed, jangan biarkan angka tak masuk akal
        # masuk ke perhitungan target).
        threshold = to_vip_metric(target_row.volume_threshold_usd)
        aop_threshold = to_vip_metric(target_row.aop_threshold_usd or "0")
    except ValueError as exc:
        print(f"ERROR: metrik VIP server tidak masuk akal ({exc}) — STOP.")
        return 2
    volume_30d = vip["volume_30d"] or Decimal("0")
    aop_30d = vip["aop_30d"]

    # Threshold volume: katalog; kalau status akun bilang lain untuk tier
    # berikutnya, pakai nilai status (evaluasi live akun ini) + beri tahu.
    if (vip["next_tier"] == target_tier
            and vip["next_volume_threshold"] is not None
            and vip["next_volume_threshold"] != threshold):
        print(f"[warn] threshold tier {target_tier} menurut status akun "
              f"(${vip['next_volume_threshold']}) beda dengan katalog "
              f"(${threshold}) — pakai nilai status akun.")
        threshold = vip["next_volume_threshold"]
    if args.target_volume is not None:
        # None-check eksplisit: Decimal("0") itu falsy, jadi `or` akan
        # diam-diam menggantinya dengan threshold.
        if args.target_volume <= 0:
            print(f"ERROR: --target-volume harus lebih besar dari 0 "
                  f"(diberikan ${args.target_volume}). STOP.")
            return 2
        target_volume = args.target_volume
        if target_volume < threshold:
            print(f"[warn] target volume ${target_volume} di bawah threshold "
                  f"tier {target_tier} (${threshold}) — tier TIDAK akan "
                  "tercapai dengan target ini.")
    else:
        target_volume = threshold

    # --- Spot config: asset map + aturan pair (validasi status) ---
    cfg, asset_by_ledger_id, rules = load_spot_config(vip_client, symbol)
    if leg < rules.min_notional:
        print(f"ERROR: leg ${leg} di bawah minNotionalQuote "
              f"${rules.min_notional} untuk {symbol}. STOP.")
        return 2
    if leg > rules.max_market_notional:
        print(f"ERROR: leg ${leg} di atas maxMarketNotionalQuote "
              f"${rules.max_market_notional} untuk {symbol}. STOP.")
        return 2

    # --- Fee rate efektif (taker + reserve) — keduanya dari server ---
    fee_row = get_fee_rates(client, vip_client, symbol, sub, catalog,
                            vip["tier"])
    if fee_row is None:
        print("ERROR: fee rates tidak bisa dibaca dari server. Reserve fee "
              "TIDAK BOLEH diasumsikan sama dengan taker fee — tanpa reserve "
              "rate, cek saldo BUY tidak bisa dipercaya. STOP.")
        return 2
    taker_rate = Decimal(str(fee_row.taker_fee_rate_percent)) / Decimal("100")
    reserve_rate = Decimal(str(fee_row.reserve_fee_rate_percent)) / Decimal("100")
    print(f"Fee {symbol}: taker {fee_row.taker_fee_rate_percent}% "
          f"(VIP {fee_row.vip_tier}), reserve {fee_row.reserve_fee_rate_percent}%")

    # --- Saldo Trading (asset_id + skala 1e18) ---
    try:
        balances = get_balances(client, sub, asset_by_ledger_id)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: saldo tidak bisa dibaca dari server ({exc}) — STOP.")
        return 2
    quote_bal = balances.get(rules.quote_asset, {}).get("available", Decimal("0"))
    base_bal = balances.get(rules.base_asset, {}).get("available", Decimal("0"))
    print(f"VIP sekarang: tier {vip['tier']} (volume tier {vip['volume_tier']}, "
          f"AOP tier {vip['aop_tier']})")
    print(f"Volume 30 hari: ${volume_30d} / target ${target_volume} "
          f"(tier {target_tier})")
    # Kelayakan AWAL memakai aturan yang sama dengan verdict akhir:
    # angka 'unknown' di atas target BUKAN "OK", dan metrik yang tidak
    # terpercaya tidak bisa dipakai untuk menyatakan BELUM LAYAK.
    # Jalur volume dan equity (AOP) dinilai TERPISAH (dok resmi
    # Polyester: tier lolos lewat volume ATAU equity — salah satu cukup,
    # yang lebih tinggi yang menang).
    volume_num_ok = volume_30d >= target_volume
    aop_num_ok = aop_30d is not None and aop_30d >= aop_threshold
    volume_ok_now = volume_num_ok and quality_confirms(vip["volume_quality"])
    aop_ok_now = aop_num_ok and quality_confirms(vip["aop_quality"])
    if aop_30d is not None:
        print(f"Rata-rata AOP 30 hari: ${aop_30d} / butuh ${aop_threshold} "
              f"(tier {target_tier})")
    volume_unproven_now = (not volume_ok_now
                           and not quality_trusted(vip["volume_quality"]))
    aop_unproven_now = (not aop_ok_now
                        and not quality_trusted(vip["aop_quality"]))
    volume_label_now = ("OK" if volume_ok_now
                        else "BELUM TERBUKTI" if volume_unproven_now else "BELUM")
    aop_label_now = ("OK" if aop_ok_now
                     else "BELUM TERBUKTI" if aop_unproven_now else "BELUM")
    if volume_ok_now or aop_ok_now:
        plan_verdict = "LAYAK (menunggu evaluasi server)"
    elif volume_unproven_now or aop_unproven_now:
        plan_verdict = "BELUM BISA DINILAI (kualitas metrik tidak terbukti)"
    else:
        plan_verdict = "BELUM LAYAK"
    print(f"Kelayakan VIP {target_tier}: volume {volume_label_now} | AOP "
          f"{aop_label_now} -> {plan_verdict}")
    if not aop_num_ok and not volume_ok_now:
        if aop_30d is not None:
            print("[PERINGATAN] Jalur equity (AOP) masih di bawah syarat "
                  f"tier {target_tier} (${aop_30d} / butuh ${aop_threshold}). "
                  "Volume saja tidak menaikkan AOP (rata-rata saldo 30 hari, "
                  "bergerak lambat) — tapi tier lolos lewat volume ATAU "
                  "equity, salah satu cukup.")
        else:
            print("[PERINGATAN] AOP 30 hari tidak terbaca — jalur equity "
                  "tidak bisa dinilai; tier tetap bisa lolos lewat jalur "
                  "volume.")
    # Kelengkapan metrik server: angka volume/AOP yang tidak lengkap
    # adalah lower bound — sisa volume yang dihitung dari angka itu bisa
    # lebih besar dari sebenarnya (bot bisa kebanyakan trip). Laporan
    # akhir akan memakai angka akhir server + kualitasnya.
    vol_note = quality_note(vip["volume_quality"], "volume")
    aop_note = quality_note(vip["aop_quality"], "AOP")
    if vol_note or aop_note:
        print("[PERINGATAN] " + "; ".join(
            n for n in (vol_note, aop_note) if n)
            + " — sisa volume yang dihitung bisa lebih besar dari "
              "sebenarnya; jangan anggap target belum tercapai hanya "
              "karena angka ini di bawah threshold.")
    print(f"Saldo Trading {rules.quote_asset} available: {quote_bal} "
          f"(base {rules.base_asset} available: {base_bal})")
    print(f"Aturan {symbol}: status {rules.status}, minNotional "
          f"${rules.min_notional}, maxMarketNotional ${rules.max_market_notional}, "
          f"tick {rules.tick_size}, step {rules.step_size}, "
          f"minQtyBase {rules.min_qty_base}")

    remaining = target_volume - volume_30d
    if remaining <= 0:
        if quality_confirms(vip["volume_quality"]):
            print("Target volume sudah tercapai (menurut status server). "
                  "Tidak ada yang dilakukan.")
            return 0
        # Angka server di atas target TAPI kualitasnya tidak terbukti:
        # JANGAN klaim "sudah tercapai" — dan bot tidak bisa menghitung
        # sisa volume dari angka yang tidak bisa dipercaya. Fail-closed.
        print("[PERINGATAN] Angka volume server di atas target "
              f"(${volume_30d}), TAPI kualitas metriknya tidak terbukti "
              "(bukan complete / lower bound) — tidak bisa dipastikan "
              "target sudah tercapai. STOP — cek metrik server dulu "
              "sebelum jalan lagi.")
        return 2
    # Per round trip, volume = BUY notional + SELL notional (keduanya
    # settled fills; SELL sedikit lebih kecil karena fee + slippage).
    trips_needed = int((remaining / (leg * 2)).to_integral_value(rounding=ROUND_CEILING))
    trips_needed = min(trips_needed, args.max_trips)
    est_fee = remaining * taker_rate
    print(f"Rencana: ~{trips_needed} round trip @ ${leg}/kaki "
          f"(sisa volume ${remaining}, estimasi fee taker ~${est_fee:.2f}; "
          "loop berhenti saat volume AKTUAL tercapai / max trip)")
    if dry_run:
        print("DRY RUN — tidak ada order yang dikirim. Pakai --live untuk jalan.")
        return 0

    # BUY butuh leg + fee yang di-reserve server (reserve rate), bukan
    # leg x 2 — BUY dan SELL berurutan, dana yang sama dipakai ulang.
    buy_cost = leg * (Decimal("1") + reserve_rate)
    if quote_bal < buy_cost:
        print(f"Saldo {rules.quote_asset} {quote_bal} tidak cukup untuk satu "
              f"BUY ${leg} (+ fee reserve ~${leg * reserve_rate:.2f}). STOP.")
        return 2

    # Subaccount mode: cancel_all saat shutdown hanya aman kalau
    # Subaccount ini memang khusus bot. Periksa eksplisit SEBELUM order
    # pertama: Subaccount harus bersih dari order terbuka untuk pair ini.
    if sub is not None:
        try:
            start_open = list_open_all_orders(client, sub)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: order terbuka di Subaccount tidak bisa diperiksa "
                  f"({exc}) — cancel_all tidak bisa dijamin aman. STOP.")
            return 2
        start_foreign = foreign_open_orders_for_pair(
            start_open, rules.symbol_id, set())
        if start_foreign:
            print(f"ERROR: Subaccount {sub} TIDAK khusus bot — ada "
                  f"{len(start_foreign)} order terbuka untuk {symbol} yang "
                  "bukan dari bot. cancel_all akan ikut membatalkannya. "
                  "Pakai Subaccount kosong, atau jalan di Main Account. STOP.")
            return 2
        print(f"[info] Subaccount {sub} bersih (tidak ada order terbuka "
              f"untuk {symbol}) — cancel_all saat shutdown aman.")

    trips_done = 0
    volume_added = Decimal("0")
    fees_paid: dict[str, Decimal] = {}
    leftover_base = Decimal("0")
    stopped_reason = ""
    # Posisi terbuka untuk pemulihan Ctrl+C: BUY yang sudah settle tapi
    # SELL belum selesai. leftover_base hanya diisi di jalur SELL gagal/
    # sebagian — interupsi di tengah trip tidak melewati jalur itu.
    open_position_base = Decimal("0")
    trip_buy_cid = None                # cid BUY trip yang sedang berjalan
    trip_base_before = Decimal("0")    # saldo base sebelum BUY trip ini
    interrupted = False                # Ctrl+C di tengah loop
    position_unverified = False        # posisi Ctrl+C tidak bisa dipastikan
    abnormal_stop = False              # berhenti abnormal (hasil BUY tak pasti) -> rc 2
    own_order_ids: list[str] = []
    consecutive_errors = 0
    consecutive_not_admitted = 0

    fail_closed_error = None
    shutdown_verify_error = None
    remaining_orders = None
    try:
        # Loop dikendalikan VOLUME FILL AKTUAL (volume_added), bukan jumlah
        # round trip perkiraan: SELL selalu sedikit lebih kecil dari BUY
        # (fee + slippage), jadi trips_needed dari rencana bisa kurang.
        while volume_added < remaining and trips_done < args.max_trips:
            # Saldo dicek ulang sebelum SETIAP BUY — hasil SELL setelah
            # fee + slippage bisa lebih kecil dari leg.
            balances = get_balances(client, sub, asset_by_ledger_id)
            quote_bal = balances.get(rules.quote_asset, {}).get("available", Decimal("0"))
            base_before = balances.get(rules.base_asset, {}).get("available", Decimal("0"))
            trip_base_before = base_before
            if quote_bal < buy_cost:
                stopped_reason = (f"saldo {rules.quote_asset} {quote_bal} tidak cukup "
                                  f"untuk BUY berikutnya (${buy_cost:.2f} incl. fee reserve).")
                break

            # ---- BUY ----
            buy_cid = f"vol-{tag}-{trips_done}-buy-{uuid.uuid4().hex[:8]}"
            own_order_ids.append(buy_cid)
            trip_buy_cid = buy_cid
            try:
                buy_state, buy_fills = run_order_with_recovery(
                    client,
                    lambda: place_market_buy(client, symbol, sub, leg, buy_cid),
                    buy_cid, sub, "BUY")
            except NotAdmittedError as exc:
                # Server tidak pernah menerima BUY: tidak ada posisi baru,
                # aman lanjut — TAPI dibatasi, jangan loop tanpa batas.
                # BUY ini tidak pernah terkirim -> bersihkan penanda trip
                # supaya pemulihan posisi tidak terpicu olehnya.
                trip_buy_cid = None
                consecutive_not_admitted += 1
                print(f"[trip {trips_done}] BUY tidak diterima server ({exc}) "
                      f"[gagal beruntun {consecutive_not_admitted}/"
                      f"{MAX_CONSECUTIVE_NOT_ADMITTED}]")
                if consecutive_not_admitted >= MAX_CONSECUTIVE_NOT_ADMITTED:
                    stopped_reason = (f"BUY tidak diterima server "
                                      f"{consecutive_not_admitted}x beruntun — "
                                      "bot berhenti (cek API key / pair / saldo).")
                    break
                time.sleep(args.sleep)
                continue
            except UnknownOutcomeError as exc:
                stopped_reason = (f"hasil BUY tidak bisa dipastikan ({exc}) — "
                                  "bot BERHENTI, jangan kirim order baru. Cek manual.")
                # Berhenti abnormal: hasil BUY tak pasti -> rc 2 walau
                # pemulihan saldo sesudahnya berhasil memverifikasi posisi.
                abnormal_stop = True
                break
            except Exception as exc:  # noqa: BLE001
                consecutive_errors += 1
                print(f"[trip {trips_done}] BUY gagal ({exc}) "
                      f"[error beruntun {consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}]")
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    stopped_reason = "terlalu banyak error beruntun."
                    break
                time.sleep(args.sleep)
                continue
            consecutive_errors = 0
            consecutive_not_admitted = 0

            buy_notional, _buy_gross, bought_net, buy_fees = fills_summary(
                buy_fills, rules.base_asset, rules.quote_asset, side="buy")
            if buy_notional <= 0 or bought_net <= 0:
                stopped_reason = (f"BUY terisi 0 (notional {buy_notional}, "
                                  f"net {bought_net}) — berhenti.")
                break
            # Catat volume + fee BUY SEGERA setelah BUY settled — jangan
            # tunggu SELL: kalau SELL gagal / posisi tidak bisa dijual,
            # volume dan fee BUY tetap tercatat di laporan.
            volume_added += buy_notional
            add_fees(fees_paid, buy_fees)
            print(f"[trip {trips_done}] BUY settled: ${buy_notional} -> "
                  f"net {bought_net} {rules.base_asset} "
                  f"(fee: {buy_fees}; volume BUY tercatat: "
                  f"${volume_added} / ${remaining})")

            # Cross-check saldo live: base yang benar-benar masuk akun
            # bisa beda dari aritmetika fill (mekanisme fee). Jangan
            # pernah coba jual lebih dari yang ada di akun.
            sell_basis = bought_net
            held_base = bought_net
            try:
                live_bal = get_balances(client, sub, asset_by_ledger_id)
                live_bought = (live_bal.get(rules.base_asset, {}).get("available", Decimal("0"))
                               - base_before)
                held_base = live_bought
                if abs(live_bought - bought_net) > rules.step_size:
                    print(f"[warn] base masuk akun {live_bought} beda dari net fill "
                          f"{bought_net} (selisih {live_bought - bought_net}) — "
                          "pakai yang lebih kecil untuk SELL.")
                    sell_basis = min(bought_net, live_bought)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] baca saldo setelah BUY gagal ({exc}) — pakai net fill.")

            # Posisi terbuka mulai di sini: BUY sudah settle, SELL belum.
            open_position_base = held_base
            trip_buy_cid = None

            # ---- SELL: kuantitas NET, dibulatkan ke bawah ke step size ----
            sell_qty = floor_to_step(sell_basis, rules.step_size)
            if sell_qty <= 0 or sell_qty < rules.min_qty_base:
                leftover_base = held_base
                stopped_reason = (f"sisa BUY {held_base} {rules.base_asset} di bawah "
                                  f"minQtyBase {rules.min_qty_base} setelah dibulatkan "
                                  "ke step — tidak bisa dijual, bot berhenti.")
                break
            sell_cid = f"vol-{tag}-{trips_done}-sell-{uuid.uuid4().hex[:8]}"
            own_order_ids.append(sell_cid)
            try:
                _sell_state, sell_fills = run_order_with_recovery(
                    client,
                    lambda: place_market_sell(client, symbol, sub, sell_qty,
                                              sell_cid),
                    sell_cid, sub, "SELL")
            except Exception as exc:  # noqa: BLE001 — SELL gagal apa pun
                # Posisi BUY masih di tangan: BERHENTI, jangan BUY lagi.
                leftover_base = held_base
                stopped_reason = (f"SELL gagal/tidak jelas ({exc}) — posisi "
                                  f"{held_base} {rules.base_asset} masih di tangan.")
                break

            sell_notional, sold_gross, _sell_net, sell_fees = fills_summary(
                sell_fills, rules.base_asset, rules.quote_asset, side="sell")
            # Posisi menurut fill segera diperbarui: kalau interupsi terjadi
            # sebelum blok sisa-live selesai, pemulihan Ctrl+C memakai angka
            # ini sebagai ekspektasi (bukan held_base yang sudah terjual).
            open_position_base = bought_net - sold_gross
            # Volume SELL dicatat terpisah setelah SELL settled (volume
            # BUY sudah tercatat di atas — jangan dihitung dua kali).
            add_fees(fees_paid, sell_fees)

            # Sisa posisi: SALDO LIVE yang menentukan, bukan aritmetika
            # fill. Fee SELL selalu dalam quote (validasi proto: SELL
            # wajib pakai QUOTE fee asset), jadi tidak ada mekanisme fee
            # SELL dalam base yang perlu ditebak — saldo live tetap jadi
            # pengaman kalau ada selisih apa pun. Aritmetika fill
            # (bought_net - sold_gross) hanya cross-check.
            residual_fills = bought_net - sold_gross
            dust = rules.step_size
            try:
                live_bal = get_balances(client, sub, asset_by_ledger_id)
                leftover_live = (live_bal.get(rules.base_asset, {}).get("available", Decimal("0"))
                                 - base_before)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] baca saldo setelah SELL gagal ({exc}) — pakai aritmetika fill.")
                leftover_live = residual_fills
            if abs(leftover_live - residual_fills) > dust:
                print(f"[warn] sisa live {leftover_live} beda dari sisa aritmetika "
                      f"fill {residual_fills} — pakai angka live.")
            # Volume dari fills yang sudah settle tetap dihitung, walau
            # trip ini berakhir sebagian (jujur soal volume aktual).
            # Volume BUY sudah tercatat; di sini hanya SELL yang ditambah.
            volume_added += sell_notional
            if leftover_live > dust:
                leftover_base = leftover_live
                open_position_base = leftover_live
                stopped_reason = (f"SELL terisi sebagian: sisa {leftover_live} "
                                  f"{rules.base_asset} belum terjual (aritmetika fill: "
                                  f"{residual_fills}) — bot berhenti, tidak BUY lagi.")
                break
            open_position_base = Decimal("0")  # posisi tertutup penuh
            trips_done += 1
            print(f"[trip {trips_done}] SELL settled: ${sell_notional} "
                  f"(volume trip: ${buy_notional + sell_notional}, "
                  f"volume aktual kumulatif: ${volume_added} / ${remaining})")
            time.sleep(args.sleep)
    except ValueError as exc:
        # Fail-closed: data dari server tidak sesuai yang terverifikasi
        # (mis. fee_asset tak dikenal, atau trade SELL dengan fee base).
        # Berhenti — jangan tebak, jangan lanjutkan order berikutnya.
        fail_closed_error = exc
        stopped_reason = f"FAIL-CLOSED: {exc}"
        print(f"[FAIL-CLOSED] {exc}")
    except KeyboardInterrupt:
        print("\nDihentikan manual (Ctrl+C).")
        interrupted = True
        stopped_reason = "dihentikan manual (Ctrl+C)."
        # Posisi TIDAK dipulihkan di sini: saldo available baru boleh
        # dibaca SETELAH finally membatalkan order yang sedang berjalan
        # dan memverifikasi tidak ada yang tersisa (lihat pemulihan
        # setelah finally). Selama SELL masih terbuka, kuantitasnya
        # RESERVED — available tidak mencerminkan posisi.
    finally:
        # Mode Main: HANYA order bot sendiri.
        if sub is None:
            cancel_own_orders(client, own_order_ids, sub)
        else:
            # Mode Subaccount: cancel_all HANYA kalau semua order terbuka
            # untuk pair ini adalah milik bot. Kalau ada order asing (atau
            # daftarnya tidak bisa dibaca), batalkan hanya order bot.
            # BATASAN (race condition): pemeriksaan ini tidak menutup celah
            # order lain yang masuk SETELAH pemeriksaan tetapi SEBELUM
            # cancel_all dieksekusi. Karena itu Subaccount HARUS
            # benar-benar khusus bot — tanpa aktivitas manual atau bot
            # lain selama bot berjalan.
            try:
                end_open = list_open_all_orders(client, sub)
                end_foreign = foreign_open_orders_for_pair(
                    end_open, rules.symbol_id, set(own_order_ids))
            except Exception as exc:  # noqa: BLE001
                shutdown_verify_error = exc
                end_foreign = None
            if end_foreign:
                print(f"[PERINGATAN] ada {len(end_foreign)} order terbuka "
                      f"untuk {symbol} yang bukan dari bot — cancel_all "
                      "DIBATALKAN, hanya order bot yang dibatalkan.")
                cancel_own_orders(client, own_order_ids, sub)
                shutdown_verify_error = shutdown_verify_error or RuntimeError(
                    "order asing di Subaccount saat shutdown")
            elif end_foreign is not None:
                cancel_all_for_pair(client, symbol, sub)
            else:
                print("[warn] order terbuka tidak bisa diperiksa — cancel_all "
                      "dibatalkan, hanya order bot yang dibatalkan.")
                cancel_own_orders(client, own_order_ids, sub)
        try:
            remaining_orders = verify_no_own_open_orders(client, own_order_ids, sub)
        except Exception as exc:  # noqa: BLE001
            shutdown_verify_error = exc
            print(f"[warn] verifikasi order terbuka gagal: {exc}")
        if remaining_orders:
            print(f"[PERINGATAN] order bot masih terbuka: {remaining_orders} "
                  "— cek manual di dashboard.")
        elif remaining_orders == []:
            print("[shutdown] tidak ada order bot yang tersisa.")

    # --- Pemulihan posisi (SETELAH shutdown) — SEMUA jalur abnormal ---
    # Pemulihan TIDAK hanya untuk Ctrl+C: setiap jalur yang berhenti
    # setelah BUY mulai dikirim bisa meninggalkan posisi yang belum
    # dilaporkan — Ctrl+C, UnknownOutcomeError (hasil BUY tak pasti),
    # fail-closed saat membaca data fill (BUY/SELL settled tapi fill
    # tidak valid), error beruntun. Syarat: ada BUY yang mungkin
    # terkirim (trip_buy_cid) atau posisi terbuka (open_position_base),
    # DAN posisi belum ditentukan dari saldo live di jalur SELL gagal/
    # sebagian (leftover_base > 0). NotAdmitted membersihkan trip_buy_cid
    # (server tidak pernah menerima BUY) sehingga tidak memicu pemulihan.
    #
    # Saldo available HANYA boleh dibaca setelah order yang sedang
    # berjalan dibatalkan + diverifikasi terminal: selama SELL masih
    # terbuka, kuantitasnya RESERVED dan available akan melaporkan
    # posisi terlalu kecil. Kalau pembatalan/verifikasi gagal, posisi
    # TIDAK BOLEH dinyatakan nol — laporkan TIDAK TERVERIFIKASI.
    #
    # BATASAN: recovered = live_base - trip_base_before mengasumsikan
    # tidak ada aktivitas BTC lain selama bot berjalan (lihat cross-check).
    position_uncertain = (trip_buy_cid is not None
                          or open_position_base > 0)
    position_determined = leftover_base > 0
    tag = "[Ctrl+C]" if interrupted else "[posisi]"
    if position_uncertain and not position_determined:
        if shutdown_verify_error is not None or remaining_orders:
            leftover_base = None  # sentinel: tidak terverifikasi
            position_unverified = True
            print(f"{tag} posisi terbuka TIDAK TERVERIFIKASI — pembatalan "
                  "atau verifikasi order gagal; jangan anggap posisi nol.")
        elif fail_closed_error is not None:
            # Data fill tidak valid setelah BUY dikirim: posisi tidak bisa
            # dihitung dari saldo live + data fill (fill-nya tidak bisa
            # dicocokkan) -> TIDAK TERVERIFIKASI. Saldo live tetap dibaca
            # sebagai observasi (BUKAN verdict) supaya user bisa cek manual.
            leftover_base = None
            position_unverified = True
            try:
                live_bal = get_balances(client, sub, asset_by_ledger_id)
                live_base = live_bal.get(rules.base_asset, {}).get("available", Decimal("0"))
                observed = live_base - trip_base_before
                print(f"{tag} observasi (BELUM TERVERIFIKASI): saldo live berubah "
                      f"{observed} {rules.base_asset} sejak awal trip — angka ini "
                      "tidak bisa dicocokkan dengan data fill (tidak valid); "
                      "jangan dipakai untuk SELL, cek manual di dashboard.")
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] saldo live juga tidak bisa dibaca ({exc}).")
        else:
            try:
                live_bal = get_balances(client, sub, asset_by_ledger_id)
                live_base = live_bal.get(rules.base_asset, {}).get("available", Decimal("0"))
                recovered = live_base - trip_base_before
                expected = open_position_base  # posisi menurut fill bot
                if expected > 0 and recovered <= 0:
                    # Kontradiksi: fill bilang bot memegang base, tapi
                    # saldo live tidak bertambah — jangan klaim nol.
                    leftover_base = None
                    position_unverified = True
                    print(f"{tag} posisi TIDAK TERVERIFIKASI: fill bot mencatat "
                          f"{expected} {rules.base_asset}, saldo live tidak "
                          "bertambah — ada aktivitas di luar bot atau baca saldo "
                          "tidak konsisten; jangan anggap posisi nol.")
                elif recovered > 0:
                    if expected > 0 and abs(recovered - expected) > rules.step_size:
                        print(f"[warn] saldo live naik {recovered} {rules.base_asset} "
                              f"selama trip, tapi fill bot hanya {expected} — "
                              "selisihnya kemungkinan aktivitas BTC di luar bot "
                              "(transaksi manual / bot lain). Angka yang "
                              "dilaporkan = saldo live; cek manual sebelum jual.")
                    leftover_base = recovered
                    open_position_base = recovered
                    if interrupted:
                        stopped_reason = (f"dihentikan manual (Ctrl+C) di tengah round "
                                          f"trip — posisi terbuka {recovered} {rules.base_asset} "
                                          "masih di akun.")
                    print(f"{tag} posisi terbuka: {recovered} {rules.base_asset} "
                          "— jual manual atau jalankan bot lagi.")
                else:
                    open_position_base = Decimal("0")
                    print(f"{tag} tidak ada posisi terbuka (saldo live tidak "
                          "bertambah selama trip ini).")
            except Exception as exc:  # noqa: BLE001
                leftover_base = None
                position_unverified = True
                print(f"[warn] posisi terbuka tidak bisa dipulihkan dari saldo "
                      f"live ({exc}) — jangan anggap posisi nol.")

    # --- Status akhir: baca ulang VIP — AOP dan volume server bisa
    # bergerak selama bot jalan; laporan akhir harus memakai angka akhir,
    # bukan snapshot awal. ---
    vip_final = None
    try:
        vip_final = get_vip_state(vip_client)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] status VIP akhir tidak bisa dibaca ({exc}) — "
              "laporan akhir memakai snapshot awal.")

    # --- Laporan akhir: jujur soal target & kelayakan ---
    # volume_now = ESTIMASI LOKAL (snapshot awal server + fill bot).
    # Angka ini BUKAN angka final server: metrik server bisa tertinggal,
    # dan bisa sudah mencakup fill bot. Target hanya boleh dinyatakan
    # tercapai kalau angka AKHIR SERVER mengonfirmasinya.
    #
    # Otoritas KELAYAKAN akhir adalah EVALUASI TIER SERVER (field tier
    # di status VIP), bukan angka mentah yang dihitung ulang bot:
    # - tier (server) >= target -> tier SUDAH diberikan server.
    # - volume_tier ATAU aop_tier (server) >= target -> layak, menunggu
    #   evaluasi per-jam berikutnya. Jalur volume dan equity dinilai
    #   TERPISAH (dok resmi Polyester): salah satu cukup — AOP rendah
    #   tidak memblokir jalur volume, begitu pun sebaliknya.
    # - angka volume server >= target DAN kualitasnya mengonfirmasi
    #   (complete / lower bound) tapi tier-nya belum -> metrik sudah
    #   sampai, evaluasi tier belum menyusul. Angka 'unknown' di atas
    #   target BUKAN konfirmasi.
    # - hanya hitungan bot yang cukup -> belum dikonfirmasi apa pun.
    # - metrik tidak terpercaya (lower bound / unknown) dan angka server
    #   belum mengonfirmasi -> TIDAK BISA DINILAI, bukan BELUM LAYAK.
    # - status akhir tidak terbaca -> TIDAK BISA DINILAI (jangan menebak).
    volume_now = volume_30d + volume_added
    server_volume_final = vip_final["volume_30d"] if vip_final is not None else None
    vol_quality = vip_final.get("volume_quality") if vip_final is not None else None
    aop_quality = vip_final.get("aop_quality") if vip_final is not None else None
    # Konfirmasi HANYA dari angka yang boleh mengonfirmasi: lengkap ATAU
    # lower bound yang diketahui. Angka 'unknown' yang melewati target
    # BUKAN konfirmasi — tidak ada bukti itu lower bound yang valid.
    server_confirms = (server_volume_final is not None
                       and server_volume_final >= target_volume
                       and quality_confirms(vol_quality))
    local_ok = volume_now >= target_volume
    aop_final = vip_final["aop_30d"] if vip_final is not None else None
    # AOP akhir yang tidak terbaca TIDAK BOLEH diganti AOP awal: angka
    # awal adalah snapshot sebelum run, bukan bukti kelayakan akhir.
    # Sama seperti volume: angka AOP 'unknown' di atas threshold BUKAN
    # bukti leg AOP lolos.
    aop_ok = (aop_final is not None and aop_final >= aop_threshold
              and quality_confirms(aop_quality))
    tier_final = vip_final["tier"] if vip_final is not None else None
    vol_tier_final = vip_final["volume_tier"] if vip_final is not None else None
    aop_tier_final = vip_final["aop_tier"] if vip_final is not None else None
    tier_granted = tier_final is not None and tier_final >= target_tier
    vol_tier_ok = vol_tier_final is not None and vol_tier_final >= target_tier
    aop_tier_ok = aop_tier_final is not None and aop_tier_final >= target_tier
    aop_leg_ok = aop_tier_ok or aop_ok
    aop_leg_unknown = aop_final is None and not aop_tier_ok
    print(f"\nRingkasan: {trips_done} round trip selesai, "
          f"volume aktual ditambah ${volume_added} "
          f"(volume 30 hari menurut hitungan bot ~${volume_now} / target "
          f"${target_volume} — ESTIMASI LOKAL, bukan angka server).")
    if server_volume_final is not None:
        as_of = vip_final.get("metrics_as_of")
        print(f"Volume 30 hari menurut server (akhir): "
              f"${server_volume_final}"
              + (f" (metrik per {as_of})" if as_of else "")
              + " — ini angka yang menentukan tercapai tidaknya target.")
        vol_final_note = quality_note(vol_quality, "volume")
        if vol_final_note:
            print(f"[catatan] {vol_final_note}.")
    else:
        print("Volume 30 hari akhir menurut server tidak terbaca — target "
              "tidak bisa dinyatakan tercapai.")
    if aop_final is not None:
        print(f"Rata-rata AOP 30 hari: awal ${aop_30d} -> akhir ${aop_final} "
              f"(butuh ${aop_threshold} untuk tier {target_tier})")
        aop_final_note = quality_note(aop_quality, "AOP")
        if aop_final_note:
            print(f"[catatan] {aop_final_note}.")
    elif aop_30d is not None:
        print(f"Rata-rata AOP 30 hari akhir TIDAK TERBACA — kelayakan AOP "
              f"tidak bisa dinilai dari angka (awal ${aop_30d} hanya "
              f"referensi, bukan pengganti; butuh ${aop_threshold} "
              f"untuk tier {target_tier}).")
    else:
        print("Rata-rata AOP 30 hari tidak terbaca (awal maupun akhir).")
    if vip_final is None:
        print(f"Target volume menurut hitungan bot: ~${volume_now} / "
              f"${target_volume} — status server tidak terbaca, tidak bisa "
              "dinyatakan tercapai.")
    elif server_confirms:
        print("Target volume TERCAPAI (dikonfirmasi angka server).")
    elif local_ok:
        print("Target volume TERCAPAI menurut hitungan bot, BELUM "
              "dikonfirmasi server "
              f"(angka server akhir ${server_volume_final} vs hitungan bot "
              f"~${volume_now}) — jangan anggap tier sudah naik sebelum "
              "angka server menyusul.")
    elif server_volume_final is not None and server_volume_final >= target_volume:
        # Angka server di atas target TAPI kualitasnya tidak terbukti:
        # bukan konfirmasi, dan bukan pula bukti belum tercapai.
        print(f"Target volume menurut angka server sudah di atas target "
              f"(${server_volume_final}), TAPI kualitas metriknya tidak "
              "terbukti — angka ini belum bisa dipakai sebagai konfirmasi.")
    else:
        print(f"Target volume BELUM tercapai (kurang "
              f"${target_volume - volume_now} menurut hitungan bot).")
    if tier_granted:
        volume_label = "OK (tier sudah diberikan server)"
        aop_label = "OK (tier sudah diberikan server)"
    else:
        if vol_tier_ok:
            volume_label = "OK (evaluasi server)"
        elif server_confirms:
            volume_label = "OK (angka server — evaluasi tier belum menyusul)"
        elif local_ok:
            volume_label = "OK (hitungan bot — belum dikonfirmasi server)"
        elif not quality_trusted(vol_quality):
            # Angka server belum mengonfirmasi DAN metriknya tidak
            # terpercaya: nilai sebenarnya mungkin sudah di atas target.
            volume_label = "BELUM TERBUKTI (kualitas metrik tidak terbukti)"
        else:
            volume_label = "BELUM"
        if aop_tier_ok:
            aop_label = "OK (evaluasi server)"
        elif aop_final is None:
            aop_label = "TIDAK TERBACA"
        elif aop_ok:
            aop_label = "OK"
        elif not quality_trusted(aop_quality):
            aop_label = "BELUM TERBUKTI (kualitas metrik tidak terbukti)"
        else:
            aop_label = "BELUM"
    if vip_final is None:
        verdict = "TIDAK BISA DINILAI — status VIP akhir tidak terbaca"
    elif tier_granted:
        verdict = (f"VIP {target_tier} SUDAH TERCAPAI "
                   f"(tier server: {tier_final})")
    elif vol_tier_ok or aop_tier_ok:
        verdict = "LAYAK (menunggu evaluasi server per-jam)"
    elif aop_leg_unknown and not server_confirms:
        # AOP akhir tidak terbaca HANYA memblokir kalau jalur volume
        # juga belum lolos (server_confirms False): kalau angka volume
        # server sudah mengonfirmasi target, verdictnya MENUNGGU
        # KONFIRMASI SERVER (jalur volume cukup — dok Polyester).
        verdict = "TIDAK BISA DINILAI — AOP akhir tidak terbaca"
    elif server_confirms or aop_ok:
        # Salah satu jalur mengonfirmasi lewat angka server (volume
        # ATAU AOP) — cukup untuk MENUNGGU KONFIRMASI SERVER. Jalur
        # yang satu tidak perlu menunggu jalur yang lain.
        # local_ok SENGAJA bukan dasar verdict: hitungan bot saja
        # tidak boleh membuat verdict terlihat "tinggal menunggu".
        verdict = "MENUNGGU KONFIRMASI SERVER"
    elif not vol_tier_ok and not server_confirms and not quality_trusted(vol_quality):
        # Metrik volume TIDAK terpercaya (lower bound / unknown) dan
        # angka server belum mengonfirmasi target: JANGAN klaim BELUM
        # LAYAK — nilai sebenarnya mungkin sudah di atas target.
        # Syarat local_ok SENGAJA dihapus: hitungan lokal yang masih
        # kurang bukan bukti volume sebenarnya kurang (contoh: target
        # $100.000, server $80.000 incomplete_history, lokal $90.000).
        # Guard vol_tier_ok: kalau evaluasi tier server sudah menyatakan
        # leg volume lolos, masalahnya bukan di volume.
        vol_q = quality_note(vol_quality, "volume")
        if local_ok:
            verdict = ("TIDAK BISA DINILAI — "
                       f"{vol_q}; hitungan bot sudah sampai target tapi angka "
                       "server belum mengonfirmasi")
        else:
            verdict = ("TIDAK BISA DINILAI — "
                       f"{vol_q}; angka server belum mengonfirmasi target dan "
                       "metriknya tidak terpercaya")
    elif not aop_leg_ok and not quality_trusted(aop_quality):
        # Leg AOP belum terbukti lolos DAN metrik AOP tidak terpercaya:
        # AOP sebenarnya mungkin sudah di atas threshold. Syarat
        # server_confirms SENGAJA dihapus — celah ini berlaku juga saat
        # volume belum terkonfirmasi (mis. volume incomplete + AOP
        # unknown). Guard aop_leg_ok sudah mencakup aop_tier_ok.
        aop_q = quality_note(aop_quality, "AOP")
        verdict = ("TIDAK BISA DINILAI — "
                   f"{aop_q}; kelayakan AOP belum bisa dinilai")
    else:
        verdict = "BELUM LAYAK"
    print(f"Kelayakan VIP {target_tier}: volume {volume_label} | AOP "
          f"{aop_label} -> {verdict}")
    if fees_paid:
        print(f"Fee tercatat (signed; negatif = rebate): {fees_paid}")
    if stopped_reason:
        print(f"Berhenti: {stopped_reason}")
    if leftover_base is None:
        if fail_closed_error is not None:
            unverified_cause = "data fill tidak valid"
        elif shutdown_verify_error is not None or remaining_orders:
            unverified_cause = "pembatalan/verifikasi order gagal"
        elif interrupted:
            unverified_cause = "Ctrl+C (pembatalan/verifikasi atau baca saldo gagal)"
        else:
            unverified_cause = "baca saldo gagal atau tidak konsisten"
        print(f"SISA POSISI: TIDAK TERVERIFIKASI — posisi {rules.base_asset} "
              f"tidak bisa dipastikan ({unverified_cause}) — cek manual di "
              "dashboard sebelum jalan lagi.")
    elif leftover_base > 0:
        print(f"SISA POSISI: {leftover_base} {rules.base_asset} masih di akun "
              "— jual manual atau tunggu keputusan lo.")
    if fail_closed_error is not None:
        return 2
    if shutdown_verify_error is not None or remaining_orders:
        print("Jalan selesai dengan peringatan shutdown — cek manual di "
              "dashboard sebelum menjalankan bot lagi.")
        return 2
    if position_unverified:
        print("Jalan selesai dengan posisi tidak terverifikasi — cek manual "
              "di dashboard sebelum menjalankan bot lagi.")
        return 2
    if abnormal_stop:
        print("Jalan berhenti karena hasil BUY tidak bisa dipastikan — cek "
              "manual di dashboard sebelum menjalankan bot lagi.")
        return 2
    return 0




if __name__ == "__main__":
    raise SystemExit(main())
