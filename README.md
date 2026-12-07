# Moodle pranešimų ir laikinų kanalų Discord botas

**Discord botas**, sukurtas automatizuoti Moodle atsiskaitymų priminimus ir palengvinti bendrą darbą laikinuose teksto bei balso kanaluose. Botas periodiškai nuskaito Moodle `.ics` kalendoriaus nuorodas, siunčia priminimus apie artėjančius terminus, atnaujina savo būsenos juostą (*Rich Status*) ir leidžia viena komanda susikurti laikiną darbo erdvę pasirinktam moduliui ar temai.

---

## Pagrindinės funkcijos

* **Moodle `.ics` kalendorių stebėjimas:**
  * Palaiko kelias kalendoriaus nuorodas viename serveryje (pvz., atskiriems moduliams ar bendram tvarkaraščiui).
  * Siunčia spalvomis koduotus pranešimus (*Embed*) likus pasirinktam dienų skaičiui iki termino (numatyta: `7, 3, 1` d.).
  * Automatiškai paslepia `authtoken` parametrą peržiūrint sukonfigūruotų šaltinių sąrašą.
* **Dinaminis būsenos tekstas (*Rich Status*):**
  * Boto profilyje narių sąraše kas minutę atnaujinamas likęs laikas iki paties artimiausio atsiskaitymo (pvz., `⏰ po 2 d. 4 val. • 1 kontrolinis darbas`).
* **Laikini teksto ir balso kanalai (`/prideti`):**
  * Vienu metu sukuria susietą teksto ir balso kanalų porą pasirinktoje kategorijoje.
  * Kuriant kanalą automatiškai siūlo iš Moodle tvarkaraščių ištrauktus modulių pavadinimus (*autocomplete*).
  * Leidžia nurodyti individualų kanalo gyvavimo terminą iki **14 dienų** (pvz., `30m`, `2h`, `3d`, `14d`) arba pratęsti jį vėliau su `/pratesti`.
  * **Išmanus neaktyvumo sekimas:** kanalai automatiškai ištrinami tik tada, kai pasibaigia nustatytas laikas po to, kai balso kanale nelieka žmonių **ir** teksto kanale nerašomos naujos žinutės. Taip pat yra mygtukas **„Uždaryti kanalus dabar“** momentiniam uždarymui.
* **Teisių valdymas (`/config role`):**
  * Serverio administratoriai gali deleguoti `/config` nustatymų keitimą pasirinktai rolei (pvz., grupės seniūnui ar moderatoriams).

---

## Komandų sąrašas

### Moodle pranešimai

| Komanda | Parametrai | Aprašymas |
| :--- | :--- | :--- |
| `/moodle prideti` | `kanalas`, `dienos` *(numatyta: `7, 3, 1`)* | Atidaro formą naujai Moodle `.ics` nuorodai ir pavadinimui pridėti. |
| `/moodle sarasas` | — | Parodo visus serveryje pridėtus Moodle kalendoriaus šaltinius ir jų ID. |
| `/moodle istrinti` | `id` | Pašalina Moodle šaltinį pagal jo ID iš `/moodle sarasas`. |
| `/moodle artimiausi` | `dienos` *(numatyta: `14`)* | Parodo artimiausius atsiskaitymus iš visų pridėtų šaltinių. |

### Laikini kanalai

| Komanda | Parametrai | Aprašymas |
| :--- | :--- | :--- |
| `/prideti` | `pavadinimas`, `laikas` *(nebūtina)* | Sukuria laikiną teksto ir balso kanalą. `laikas` palaiko formatus `30m`, `2h`, `3d`, `14d` arba minutes (`1`–`20160`). |
| `/pratesti` | `laikas`, `kanalas` *(nebūtina)* | Atnaujina laikino kanalo neaktyvumo terminą (iki `14d`) ir iš naujo paleidžia laikmatį. |

### Konfigūracija (`/config`)

> Prieigą prie `/config` komandų turi vartotojai su **Manage Server** / **Administrator** teise arba priskirta valdymo role.

| Komanda | Parametrai | Aprašymas |
| :--- | :--- | :--- |
| `/config kategorija` | `kategorija` *(nebūtina)* | Nustato kategoriją, kurioje bus kuriami nauji laikini kanalai. |
| `/config laikas` | `minutes` (`1`–`20160`) | Nustato numatytąjį neaktyvumo laiką minutėmis (iki 14 d.). |
| `/config role` | `role` *(nebūtina)* | Priskiria rolę, galinčią keisti `/config` nustatymus (tik administratoriams). |
| `/config perziura` | — | Parodo dabartinę serverio konfigūraciją ir aktyvių laikinų kanalų skaičių. |

---

## Paruošimas Discord Developer Portal

1. Sukurkite naują aplikaciją [Discord Developer Portal](https://discord.com/developers/applications) ir skiltyje **Bot** sugeneruokite žetoną (`DISCORD_TOKEN`).
2. **Privileged Gateway Intents:** jokių papildomų privilegijuotų leidimų (*Message Content*, *Server Members*, *Presence*) įjungti **nereikia** — botas naudoja tik standartinius `Intents.default()`.
3. **OAuth2 → URL Generator:** pažymėkite `bot` bei `applications.commands` ir suteikite šias teises:
   * `View Channels`
   * `Send Messages`
   * `Embed Links`
   * `Manage Channels` *(būtina laikinų kanalų kūrimui ir trynimui)*

---

## Aplinkos kintamieji

| Kintamasis | Privalomas | Numatytoji reikšmė | Aprašymas |
| :--- | :---: | :--- | :--- |
| `DISCORD_TOKEN` | Taip | — | Discord boto prieigos raktas (*Token*). |
| `DB_PATH` | Ne | `/app/data/moodle_bot.db` | Kelias iki SQLite duomenų bazės failo. |
| `CHECK_INTERVAL_MINUTES` | Ne | `30` | Kas kiek minučių tikrinti Moodle `.ics` kalendorius. |
| `TZ` | Ne | `Europe/Vilnius` | Laiko juosta terminų skaičiavimui. |

---

## Diegimas ir paleidimas

### 1. Naudojant Docker Compose (rekomenduojama)

Sukurkite `docker-compose.yml` failą ir nurodykite savo `DISCORD_TOKEN`:

```yaml
services:
  moodle-bot:
    build: .
    container_name: moodle-discord-bot
    restart: unless-stopped
    environment:
      DISCORD_TOKEN: "jusu_discord_boto_tokenas"
      DB_PATH: "/app/data/moodle_bot.db"
      CHECK_INTERVAL_MINUTES: "30"
      TZ: "Europe/Vilnius"
    volumes:
      - ./data:/app/data
```

Paleiskite konteinerį:

```bash
docker compose up -d --build
```

### 2. Paleidimas lokaliai (Python 3.11+)

1. Klonuokite repozitoriją ir įdiekite priklausomybes:
   ```bash
   git clone [https://github.com/](https://github.com/)<vartotojas>/<repozitorija>.git
   cd <repozitorija>
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install discord.py aiohttp aiosqlite icalendar python-dotenv
   ```

2. Sukurkite `.env` failą pagrindiniame kataloge:
   ```env
   DISCORD_TOKEN=jusu_discord_boto_tokenas
   DB_PATH=./data/moodle_bot.db
   CHECK_INTERVAL_MINUTES=30
   TZ=Europe/Vilnius
   ```

3. Paleiskite botą:
   ```bash
   python bot.py
   ```

---

## Techninė informacija

* **Duomenų saugojimas:** visi nustatymai, sukonfigūruoti šaltiniai, išsiųstų pranešimų istorija ir aktyvūs laikini kanalai saugomi vietinėje **SQLite** (`aiosqlite`) duomenų bazėje. Paleidus atnaujintą boto versiją, lentelių struktūra atnaujinama automatiškai.
* **Atsparumas perkrovimams:** po boto ar serverio perkrovimo automatiniu būdu sutikrinami visi esami laikini balso kanalai — jei juose vis dar yra dalyvių, laikmatis lieka sustabdytas.
