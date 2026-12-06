# 🎩 Xon Mafia — Telegram Bot

**Xon Mafia** — `Python (aiogram 3 + Neon PostgreSQL / SQLite)` da yozilgan, ichida **💵 Xon Coin**, **💎 Olmos**, **🦸 Darajali Geroylar (Damage % va Himoya %)** va **🛒 Buyumlar do'koni** mavjud to'liq Telegram Mafia boti.

---

## ✨ Asosiy imkoniyatlar

### 1. Ikki xil valyuta tizimi
- **💵 Xon Coin** (botning shaxsiy puli): o'yinlar, g'alabalar, kunlik bonus, pul o'tkazish (`/send`) va ayirboshlash orqali topiladi.
- **💎 Olmos** (nodir valyuta): g'alabalar, 7-kunlik seriya bonusi, ayirboshlash va admin to'ldiruvi orqali olinadi.
- **💱 Ayirboshlash**: `250 💵 = 1 💎` sotib olish, `1 💎 = 200 💵` sotish.

### 2. 🦸 Geroylar tizimi (Damage % & Himoya %)
Har bir o'yinchi o'yinni **100 HP** bilan boshlaydi. O'yinchining faol Geroyi (Lv.1–Lv.10) uning roliga qarab ikki xil rejimda ishlaydi:
- **⚔️ Hujum rejimi (Damage beruvchi rollar: `Don`, `Mafiya`, `Manyak`, `Snayper`, `Kamikadze`)**:
  - Geroy darajasiga qarab zarba **foizda (+%)** kuchayadi (`+10%` dan `+144%` gacha!).
  - Kuchli geroylar dushmanning qalqonini yorib o'ta oladi.
- **🛡️ Himoya rejimi (Tinch/oddiy rollar: `Tinch aholi`, `Doktor`, `Komissar`, `Mashuqa`, `Advokat`)**:
  - Kechasi **🛡️ Geroy himoyasini yoqish** orqali hujum zarbasini **foizda (25% – 85% gacha)** kamaytirib tirik qolish mumkin!
- **⬆️ Daraja oshirish**: Lv.1 → Lv.10 (Lv.2–5: Xon Coin; Lv.6–10: Xon Coin + Olmos).

### 3. 🎭 Rollar (4–20 o'yinchi)
`🎩 Don`, `🔫 Mafiya`, `⚖️ Advokat`, `🔪 Manyak`, `🎯 Snayper`, `💣 Kamikadze`, `🩺 Doktor`, `🕵️ Komissar`, `💃 Mashuqa`, `👤 Tinch aholi`.

### 4. 🛒 Buyumlar do'koni
- `🛡️ Himoya` — 1 marta o'limli zarbadan saqlaydi
- `📄 Soxta hujjat` — Komissar tekshiruvida tinch bo'lib ko'rinadi
- `💊 Dorixona` — yaralanganda avtomatik `+40 HP` tiklaydi
- `🎭 Aktiv rol` — maxsus rol tushish imkoniyati

### 5. 🛠️ Admin panel, Guruhda pul berish va Rollar katalogi
- **Admin panel (`/admin`, `/user <id|@user>`)**: batafsil statistika, sahifalangan foydalanuvchilar ro'yxati, profilni ko'rish va boshqarish (`+/- Xon Coin`, `+/- Olmos`, geroy berish, faol geroy darajasini oshirish, statistikani tozalash, bloklash/blokdan chiqarish, `/set_coin`, `/set_olmos`, `/ban`, `/unban`).
- **Guruhda pul berish (`/money`, `/give`)**: `/money` bilan balansni ko'rish, xabarga reply qilib `/give 500`, `/give olmos 5`, `/money 500` yoki `@username` orqali `💵 Xon Coin` va `💎 Olmos` o'tkazish.
- **Rollar va Geroylar ro'yxati (`/characters`, `/roles`)**: barcha 10 ta rol (Damage vs Himoya bo'yicha), 8 ta geroy katalogi va o'yinchilar soniga qarab rollar taqsimoti.

---

## 🚀 Ishga tushirish

1. Kutubxonalarni o'rnating:
   ```bash
   pip install -r requirements.txt
   ```

2. `.env.example` faylidan `.env` nusxa oling va `@BotFather` tokeni hamda **Neon PostgreSQL** ulanish linkini yozing:
   ```bash
   cp .env.example .env
   ```
   `.env` ichida:
   ```env
   BOT_TOKEN=123456789:ABCDEF...
   ADMIN_IDS=123456789
   DATABASE_URL=postgresql://neondb_owner:PAROL@ep-xxxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require
   ```
   > Neon Console (`https://console.neon.tech` → Project → **Connect** → **Connection string**) dan olingan linkni to'g'ridan-to'g'ri qo'yishingiz kifoya — `sslmode`, `channel_binding` va PgBouncer `-pooler` sozlamalari avtomatik boshqariladi, barcha jadvallar (`users`, `user_heroes`, `user_items`, `transactions`) birinchi ishga tushishda avtomatik yaratiladi!
   > Agar `DATABASE_URL` bo'sh qoldirilsa, bot avtomatik lokal SQLite (`xon_mafia.db`) dan foydalanadi.

3. Botni ishga tushiring:
   ```bash
   python3 main.py
   ```

4. Botni Telegram guruhga qo'shing, admin huquqi bering va guruhda `/game` yozing!

---

## 🧪 Testlarni ishga tushirish

```bash
python3 -m pytest -v
```
