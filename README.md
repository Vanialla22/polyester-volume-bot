# Polyester Testnet — Volume Bot (naik level VIP)

Script: `polyester_volume_bot.py` — pakai SDK resmi Polyester (`polyester-sdk==0.32.0`).
Semua angka di bawah ini sudah diverifikasi live ke `api.testnet.polyester.com`
pada 29 Nov 2026 (API versi 0.93.12, env testnet).

## Cara volume dihitung

- Volume = nilai USD semua **spot fill yang settled** selama **rolling 30 hari**.
- Maker + taker sama-sama dihitung. Main Account + semua Subaccount digabung.
- Order yang tidak terisi / dibatalkan / gagal settlement **TIDAK** dihitung.
- Tier dievaluasi **per jam**; tier baru berlaku untuk fill berikutnya.
- Cek progres resmi: dashboard, atau `GET /v1/vip/status`
  (`settled_volume_30d_usd`).

## Syarat tier (volume ATAU ekuitas — yang lebih tinggi yang dipakai)

| Tier | Volume 30 hari | Ekuitas rata-rata | Fee maker / taker |
|-----:|----------------:|------------------:|-------------------:|
| 0 | — | — | 0,10% / 0,15% |
| 1 | $100.000 | $50.000 | 0,08% / 0,135% |
| 2 | $500.000 | $100.000 | 0,065% / 0,12% |
| 3 | $1.000.000 | $250.000 | 0,05% / 0,105% |
| 4 | $5.000.000 | $500.000 | 0,04% / 0,09% |
| 5 | $10.000.000 | $1.000.000 | 0,03% / 0,08% |

## Biaya ngejar volume (fee taker VIP 0 = 0,15% per fill)

Satu round trip = buy + sell, jadi volume 2x notional per kaki:

- VIP 1 ($100.000 volume) → ~$150 fee kertas (50 round trip @ $1.000/kaki)
- VIP 2 ($500.000 volume) → ~$750 fee kertas
- VIP 3 ($1.000.000 volume) → ~$1.500 fee kertas

Fee dibayar dari **dana testnet** (klaim harian gratis), jadi praktis gratis —
asal saldo cukup. Bot berhenti sendiri kalau saldo menipis.

Catatan: Polyester testnet ini **hanya spot** (24 pair, mis. BTC-USDT,
ETH-USDT, SOL-USDT). Tidak ada perpetual. Aturan BTC-USDT terverifikasi:
min notional **$5**, max market notional **$1.000.000** per order,
tick $0,01, step 0,00000001 BTC.

## Setup (sekali saja)

1. Buka https://testnet.polyester.com, connect wallet / Google / email.
2. Klaim dana testnet harian dari pop-up dashboard (butuh connect X atau
   Discord). Dana masuk ke Unified Trading Account. Klaim 1x per akun utama
   per hari UTC; tujuan klaim (Main/Subaccount) tidak bisa diubah di hari
   yang sama — jadi pilih Subaccount bot langsung saat klaim, atau klaim ke
   Main lalu pindahkan via internal transfer Trading-ke-Trading.
3. Pilih mode akun:
   - **Main Account:** kosongkan `POLYESTER_SUB_ACCOUNT_ID` di `.env`.
     Klaim harian masuk ke Main. Nanti setelah VIP naik, baru bikin
     Subaccount — volume 30 hari dihitung per root account, jadi tidak hilang.
   - **Subaccount:** buat Subaccount khusus bot, isi ID-nya di `.env`,
     pindahkan dana ke sana via internal transfer.
4. Buat **API key** di dashboard → API Keys → "Generate in browser".
   Simpan private key 64 hex (hanya tampil sekali!) + Key ID (`ak_...`).
   Beri akses **Spot Trading** untuk pair yang dipakai + **Balances**,
   dan tambahkan izin baca **status VIP**.
   Scope key dibatasi server (terverifikasi live 1 Des 2026):
   - **Mode Main Account:** cukup 1 key scope Main.
   - **Mode Subaccount:** butuh 2 key — key scope **Main** (baca status
     VIP; key ini TIDAK BISA baca saldo/fee Subaccount) + key scope
     **Subaccount** (saldo + fee + trading di Subaccount; key ini TIDAK
     BISA baca status VIP). Buat key kedua dengan akun Subaccount aktif.
5. Di folder ini:
   ```bash
   cp .env.example .env
   # isi POLYESTER_API_KEY_ID, POLYESTER_API_PRIVATE_KEY,
   # POLYESTER_SUB_ACCOUNT_ID, dan (mode Subaccount)
   # POLYESTER_SUB_API_KEY_ID, POLYESTER_SUB_API_PRIVATE_KEY di .env
   pip install "polyester-sdk==0.32.0"   # Python 3.11+
   ```

## Jalanin

```bash
# 1. Cek rencana dulu (tidak kirim order):
python polyester_volume_bot.py --dry-run

# 2. Kalau rencana oke, jalan beneran:
python polyester_volume_bot.py --live

# 3. Variasi:
python polyester_volume_bot.py --live --tier 2 --leg 2000
python polyester_volume_bot.py --live --target-volume 250000 --leg 500
```

Default: pair `BTC-USDT`, leg `$1.000` per kaki, target tier 1,
maks 200 round trip, jeda 2 detik antar trip. Tekan Ctrl+C untuk berhenti —
mode Main: bot cuma batalin ordernya sendiri; mode Subaccount: cancel-all
pair itu; lalu diverifikasi lewat `list_open` tidak ada order bot tersisa.

## Yang dilakukan bot

1. Verifikasi environment testnet dua lapis: objek environment SDK
   (`polyester-testnet` + `api.testnet.polyester.com`) dan jawaban server
   (`get_version().environment == "testnet"`). Bukan testnet → menolak jalan.
2. Baca VIP status + katalog tier dari server (threshold volume + AOP per
   tier, tanpa angka hardcode). Kelayakan VIP ditampilkan eksplisit
   (volume ATAU equity/AOP — dua jalur terpisah, salah satu cukup; dok
   resmi Polyester).
3. Baca aturan pair dari `GetSpotConfig`: status harus `PAIR_STATUS_ENABLED`,
   lalu minNotionalQuote, maxMarketNotionalQuote, tick size, step size,
   minQtyBase.
4. Baca fee rate efektif per simbol (`get_spot_fee_rates`: taker + reserve)
   dan saldo Trading per `asset_id` (saldo ledger diskala 1e18, dibagi
   1e18 → unit aset). Hitung round trip yang dibutuhkan + estimasi fee;
   tampilkan rencana. `.env` dibaca parser bawaan Python (tanpa
   python-dotenv): dicari di samping script, lalu working directory.
5. Loop (dikendalikan **volume fill aktual**, bukan jumlah trip perkiraan):
   cek saldo dulu (cukup untuk 1 BUY + fee reserve?) → **BUY market IOC**
   sebesar leg → tunggu settlement lengkap (order terminal + semua trade
   tercatat, via `wait_for_order_trades_complete`) → **volume + fee BUY
   langsung dicatat** (jangan tunggu SELL: kalau SELL gagal, volume dan
   fee BUY tetap tercatat) → **SELL market IOC** base NET yang kebeli
   (fee BUY dalam base sudah dipotong dari net, dibulatkan ke bawah ke
   step size, dicek minQtyBase) → volume SELL dicatat terpisah. Fee
   nyata per aset dibaca dari trade history (fee_asset dipetakan dulu
   dari enum `'base'`/`'quote'` ke aset pair yang sebenarnya; rebate =
   kredit; nilai enum tak dikenal, fee tanpa aset, atau fill tanpa
   qty/price → proses berhenti / fail-closed). Fee SELL selalu dalam
   quote (validasi proto OrderIntent mewajibkan SELL memakai QUOTE fee
   asset) — tidak ada fee SELL dalam base. **Dry-run terkunci: hanya
   `--live` yang mengaktifkan transaksi; `DRY_RUN` di .env diabaikan.**
6. Berhenti saat volume aktual mencapai target / max trip / saldo tidak
   cukup untuk BUY berikutnya / SELL terisi sebagian / BUY tidak diterima
   server 5x beruntun / 5 error beruntun / data tak dikenal (fail-closed).
   Sisa posisi dihitung dari **saldo live** (available sesudah SELL
   dikurangi saldo base sebelum BUY), bukan cuma aritmetika fill — saldo
   live tetap jadi pengaman kalau ada selisih apa pun. Hasil order
   yang tidak jelas dipulihkan dulu lewat order id (kalau create sudah
   mengembalikan order_id) atau client order id (kalau belum), diulang
   3x sebelum menyimpulkan; kalau tetap tidak bisa dipastikan → bot
   BERHENTI, jangan kirim order baru. Saat berhenti: mode Main → hanya
   order bot sendiri (`vol-...`) yang dibatalkan; mode Subaccount →
   cancel-all HANYA kalau Subaccount sudah diperiksa bersih saat startup
   DAN tidak ada order asing saat shutdown — kalau ada order asing,
   batalkan hanya order bot. Verifikasi lewat `list_open` (semua halaman,
   token berulang → gagal tertutup) — order manual aman. Laporan akhir
   membaca ulang status VIP: AOP awal → akhir dan volume server akhir
   ditampilkan; **target hanya dinyatakan tercapai kalau angka server
   mengonfirmasinya** (hitungan bot saja → "BELUM dikonfirmasi server").
   **Kelayakan akhir ditentukan evaluasi tier server** (`tier` /
   `volume_tier` / `aop_tier` dari status VIP akhir), bukan angka mentah
   yang dihitung ulang bot: tier sudah diberikan → "VIP N SUDAH
   TERCAPAI"; volume_tier ATAU aop_tier lolos → "LAYAK (menunggu
   evaluasi server per-jam)"; **hitungan bot saja TIDAK PERNAH jadi
   dasar verdict "MENUNGGU KONFIRMASI SERVER"** (hanya angka server
   yang boleh — volume ATAU AOP, salah satu cukup);
   **AOP akhir yang tidak terbaca TIDAK diganti AOP awal** (AOP awal
   hanya referensi) → "TIDAK BISA DINILAI — AOP akhir tidak terbaca"
   (hanya kalau jalur volume juga belum lolos);
   status akhir tidak terbaca → "TIDAK BISA DINILAI". **Ctrl+C di
   tengah round trip:** posisi terbuka dipulihkan dari saldo live
   (available base sekarang − base sebelum BUY trip ini) dan dilaporkan
   sebagai SISA POSISI — **pemulihan baru jalan SETELAH finally
   membatalkan order yang sedang berjalan + memverifikasi tidak ada
   yang tersisa**: selama SELL masih terbuka, kuantitasnya RESERVED dan
   available akan melaporkan posisi terlalu kecil. Kalau
   pembatalan/verifikasi/baca saldo gagal → posisi **TIDAK
   TERVERIFIKASI** (bukan nol), dan rc 2 (flag position_unverified —
   berlaku juga untuk baca saldo gagal, bukan cuma verifikasi order).
   **Batasan (dicatat):** rumus saldo-live mengasumsikan tidak ada
   aktivitas BTC lain selama bot berjalan — transaksi manual / bot lain
   akan tercampur; karena itu hasil live di-cross-check terhadap posisi
   menurut fill bot, selisih > dust dilaporkan + peringatan, dan
   kontradiksi (fill ada, saldo tidak bertambah) → TIDAK TERVERIFIKASI.

Market IOC dipilih supaya fill dijamin dan tidak ada order mengendap di book.
Self-trade prevention default (`EXPIRE_MAKER`) tidak jadi masalah karena
bot tidak pernah pasang limit order yang bisa ketabrak order market-nya
sendiri.

## Tes

`test_polyester_volume_bot.py` (stdlib unittest, 69 tes):

```bash
python -m unittest test_polyester_volume_bot -v
```

Mencakup: fee base / fee quote / rebate, pemetaan fee_asset, akumulasi
fee BUY+SELL, order tidak ditemukan (client id vs order id), timeout +
pemulihan, BUY tidak diterima 5x beruntun, partial fill, fee SELL dalam
quote, fee SELL dalam base ditolak, fee enum tak dikenal (fail-closed),
BUY settled + SELL gagal (volume + fee BUY tetap tercatat), target volume
dari fill aktual, pagination list_open > 5 halaman, token pagination
berulang, AOP awal vs akhir, client ditutup saat proses berakhir (atexit),
DRY_RUN terkunci (env tidak bisa mematikan), target volume 0 ditolak +
di bawah threshold diperingatkan, fee rates tak terbaca (STOP, tanpa
asumsi reserve), fee kosong nonzero + qty/price kosong (fail-closed),
pengaman cancel_all Subaccount (startup + shutdown), target volume hanya
dikonfirmasi angka server, verdict akhir dari evaluasi tier server
(tier sudah diberikan / tier fields otoritatif / status akhir tak terbaca
-> TIDAK BISA DINILAI), local_ok bukan dasar verdict MENUNGGU, AOP akhir
tak terbaca tidak diganti AOP awal, dan pemulihan posisi terbuka
berlaku untuk SEMUA jalur abnormal setelah BUY dikirim (bukan cuma
Ctrl+C): UnknownOutcomeError (hasil BUY tak pasti — posisi diverifikasi
dari saldo live, rc 2), fail-closed saat membaca data fill setelah
BUY/SELL settled (posisi TIDAK TERVERIFIKASI + rc 2, saldo live hanya
observasi; SELL tidak dilanjutkan kalau fill BUY invalid), error
beruntun. NotAdmitted tidak memicu pemulihan (server tidak pernah
menerima BUY). **Batasan (race condition):** pemeriksaan order asing
sebelum `cancel_all` di Subaccount tidak menutup celah order lain yang
masuk SETELAH pemeriksaan tetapi SEBELUM `cancel_all` — Subaccount
harus benar-benar khusus bot, tanpa aktivitas manual atau bot lain.
**Kualitas metrik VIP** (`settled_volume_quality` /
`average_aop_quality`): tiga konsep DIPISAH — `complete` (angka dapat
dipercaya), `lower_bound` (`price_unavailable` = lower bound,
`incomplete_history` = N dari 720 jam hilang = undercount), `unknown`
(`None` / status kosong / status tak dikenal — tidak ada bukti angka
itu lower bound yang valid). Hanya `complete` yang dipercaya; hanya
`complete` + `lower_bound` yang boleh MENGONFIRMASI target
(`quality_confirms`). `unknown` TIDAK BOLEH dipakai untuk menyatakan
tercapai MAUPUN belum tercapai. `incomplete_hours` divalidasi 0..720,
di luar itu jadi `unknown`. **Validasi angka metrik:** `to_decimal`
MENOLAK NaN/Infinity secara global (NaN bikin semua perbandingan
False, Infinity lolos semua cek `>=`); negatif hanya ditolak di metrik
VIP lewat `to_vip_metric` (ValueError -> STOP rc 2) — `to_decimal`
sendiri tetap menerima negatif karena fee signed boleh negatif
(rebate). AOP tak valid -> `None` (sudah ditangani sebagai "tidak
terbaca", bukan menembak seluruh status). **Validasi bentuk input:**
`quality_state`/`quality_note` memakai `_quality_parts` — tuple/list
bukan 2 elemen, string, angka, dict -> `unknown`, tidak melempar
exception saat unpacking. Konsekuensi verdict: (a) angka server >=
target baru mengonfirmasi kalau kualitasnya complete/lower_bound —
angka `unknown` di atas target BUKAN konfirmasi (juga di early-return
rencana: `remaining <= 0` + kualitas tak terpercaya -> STOP rc 2,
bukan "sudah tercapai"); (b) metrik tidak terpercaya + angka server
belum mengonfirmasi -> TIDAK BISA DINILAI, TANPA syarat `local_ok`
(hitungan lokal yang kurang bukan bukti volume sebenarnya kurang);
(c) leg AOP belum terbukti + metrik AOP tidak terpercaya -> TIDAK BISA
DINILAI, TANPA syarat volume terkonfirmasi — TAPI cabang ini hanya
tercapai kalau jalur volume juga belum lolos (ronde 6: urutan cabang
mendahulukan jalur yang lolos). **Ronde 6 (1 Des, dok resmi Polyester):**
volume dan equity (AOP) adalah DUA JALUR TERPISAH — tier lolos lewat
volume ATAU rata-rata equity 30 hari, salah satu cukup; yang lebih
tinggi yang menang. Ini membalikkan "Celah 3" ronde 3 (volume
terkonfirmasi + AOP unknown -> dulu "TIDAK BISA DINILAI", sekarang
"MENUNGGU KONFIRMASI SERVER"). Aturan yang sama dipakai
di baris kelayakan fase rencana (label "BELUM TERBUKTI", verdict awal
"BELUM BISA DINILAI").

## Troubleshooting

- `ERROR: POLYESTER_API_KEY_ID ... belum diisi` → isi `.env` dulu.
- Saldo kelihatan 0 padahal sudah klaim → cek dulu: (1) akun aktif yang
  benar (Main vs Subaccount), (2) tab Trading bukan Funding — klaim harian
  masuk ke Trading, (3) status klaim di `GET /v1/trading/daily-claim`:
  `PAYOUT_DELAYED` berarti payout tertunda dan dibayar otomatis, bukan
  hilang; jangan klaim ulang, tidak akan dibayar 2x. (4) `Available` bisa
  lebih kecil dari `Total` kalau ada order terbuka yang me-reserve dana.
- Dana di Funding tapi bot butuh di Trading → pindahkan lewat UI Transfer
  (Funding→Trading). Transfer via API hanya bisa Trading→Trading.
- Order ditolak `INSUFFICIENT_FUNDS` → klaim dana testnet lagi / kecilkan `--leg`.
- `RATE_LIMIT_EXCEEDED` → bot otomatis tunggu lalu lanjut.
- Di VM/server yang `NO_PROXY`-nya berisi alamat IPv6 dalam kurung siku
  (mis. `[::1]`), SDK bisa gagal start dengan `httpx.InvalidURL`. Jalankan
  dengan `env -u NO_PROXY -u no_proxy python polyester_volume_bot.py ...`.
- Klaim dana testnet tiap hari kalau perlu (klaim 1x per akun utama per hari
  UTC). **Checkpoint / fase testnet:** testnet berjalan per fase, bukan
  timer 30 hari tetap. Tiap checkpoint tim merekam volume + ekuitas +
  tier VIP ke Checkpoint Card (terbawa ke profil mainnet), lalu saldo
  kertas, volume, dan VIP di-reset ke nol — akun, Subaccount, API key,
  dan setting tetap. Checkpoint 1: 5 Nov 2026 07:00 UTC; Checkpoint 2:
  27 Nov 2026 13:00 UTC (mulai Deployment 3). Jadi volume yang dikejar
  bot harus tercapai SEBELUM checkpoint berikut (tanggalnya diumumkan
  tim di X/Discord). Sebelum checkpoint, pindahkan semua aset kertas ke
  Trading Account — yang di Funding / wallet luar TIDAK dihitung di
  snapshot ekuitas.

## Batasan

- Testnet saja. Mainnet Polyester belum live ("coming soon").
- Bot ini mengejar volume lewat trading spot biasa di testnet dengan dana
  kertas gratis. Jangan dipakai di mainnet / exchange lain tanpa paham
  risikonya: di market beneran, volume farming = wash trading, bisa kena
  ban akun dan fee-nya pakai uang asli.
