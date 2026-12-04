# W2A Radar · 45+

Kasdien iš Meta Ad Library (ES DSA duomenų) traukia web2app ir quiz tipo reklamas Vokietijoje, Austrijoje, Prancūzijoje, Ispanijoje, Italijoje, Nyderlanduose, Airijoje ir Švedijoje. Skaičiuoja kiekvieno reklamuotojo 45+ auditorijos dalį ir aprėpties prieaugį, o rezultatus rodo dashboard'e.

## Kaip tai veikia

- **GitHub Actions** kasdien 03:17 UTC paleidžia `radar.py fetch`. Skriptas traukia reklamas pagal raktažodžius iš `config.json` ir išsaugo dienos momentinį vaizdą į `data/`.
- Tada `radar.py build` perskaičiuoja rodiklius ir įrašo `docs/data.json`.
- **GitHub Pages** rodo dashboard'ą `docs/index.html`.

## 1. Gauk Meta Ad Library API prieigą (vienkartinai)

1. Patvirtink tapatybę Facebook'e: atsidaryk **facebook.com/ID** ir užbaik tapatybės bei vietos patvirtinimą. Tai gali užtrukti nuo kelių valandų iki kelių dienų.
2. Atsidaryk **facebook.com/ads/library/api**, spausk „Get started“ ir priimk sąlygas.
3. Eik į **developers.facebook.com** → My Apps → Create App. Tipą pasirink „Other“, tada „Business“ (arba artimiausią variantą). Užsirašyk **App ID** ir **App Secret** (App settings → Basic).
4. Atsidaryk **Graph API Explorer** (developers.facebook.com/tools/explorer), viršuje pasirink savo app, tada spausk „Generate Access Token“. Gausi trumpalaikį tokeną (galioja apie 1–2 val.).
5. Pratęsk jį iki ~60 d.: atsidaryk **Access Token Debugger** (developers.facebook.com/tools/debug/accesstoken), įklijuok tokeną, spausk „Debug“, tada apačioje „Extend Access Token“. Nukopijuok naują tokeną.

Tokenas galioja apie 60 dienų. Kai jis baigsis, dashboard'e pamatysi raudoną pranešimą. Tada pakartok 4–5 žingsnius ir atnaujink GitHub Secret (žr. 3 žingsnį žemiau).

## 2. Susikurk GitHub repozitoriją

1. Susikurk paskyrą **github.com**.
2. Spausk „New repository“. Pavadinimas, pvz., `w2a-radar`. Pasirink **Public**: nemokamas GitHub Pages veikia tik su viešomis repozitorijomis. Duomenys yra vieši Ad Library duomenys, o dashboard'as paslėptas nuo paieškos sistemų (`noindex`), bet kas žinos adresą, galės jį atsidaryti.
3. Repozitorijoje spausk „uploading an existing file“ ir įkelk šiuos failus ir aplankus: `radar.py`, `config.json`, `README.md`, `docs/index.html`. Aplanką `docs` gali tiesiog nutempti.
4. Workflow failą sukurk rankiniu būdu (Mac sistemoje paslėpti aplankai, prasidedantys tašku, dažnai nesikelia): Add file → Create new file → pavadinimas `.github/workflows/daily.yml` → įklijuok failo `daily.yml` turinį → Commit.

## 3. Įrašyk tokeną

Settings → Secrets and variables → Actions → New repository secret:

| Pavadinimas | Reikšmė | Būtina? |
|---|---|---|
| `META_ACCESS_TOKEN` | 60 d. tokenas iš 1 žingsnio | Taip |
| `META_APP_ID` | App ID | Ne, bet tada dashboard'as perspės prieš tokenui pasibaigiant |
| `META_APP_SECRET` | App Secret | Ne (kartu su App ID) |

## 4. Įjunk dashboard'ą

Settings → Pages → Source: „Deploy from a branch“ → Branch: `main`, aplankas `/docs` → Save.

Dashboard'o adresas bus `https://TAVO-VARTOTOJAS.github.io/w2a-radar/`.

## 5. Pirmas paleidimas

Actions → (jei prašo, patvirtink Actions įjungimą) → „Kasdienis traukimas“ → Run workflow.

Pirmas traukimas gali trukti kelias valandas, nes Meta riboja užklausų tempą. Jei per 5 valandas nespėja visko, likusios užklausos atliekamos kitą dieną. Toliau viskas vyksta automatiškai kasdien.

## Rodikliai

- **Aprėptis:** aktyvių reklamų ES aprėptis (unikalūs žmonės per reklamos gyvavimą), susumuota per visas reklamuotojo reklamas. Tai ne unikalūs žmonės per visą reklamuotoją.
- **Prieaugis 7 d.:** kiek aprėptis padidėjo per paskutines 7 dienas. Pilnai skaičiuojamas, kai surinkta 8+ dienų duomenų.
- **45+ / 55+ / 65+:** dalis nuo aprėpties su žinomu amžiumi.
- **Naujos 14 d.:** aktyvios reklamos, pradėtos rodyti per paskutines 14 dienų.
- **Aktyvi reklama:** matyta per paskutines 3 dienas.

## Keitimai

- **Raktažodžiai ir šalys:** redaguok `config.json` tiesiog GitHub'e (paspausk failą → pieštuko ikona).
- **Slenksčiai:** dashboard'e. Į `data.json` patenka reklamuotojai, kurių 45+ dalis bent 30% ir aprėptis bent 300 bent vienoje šalyje (`config.json` → `build`).

## Ribotumai

- Meta neskelbia komercinių reklamų išlaidų. Matome tik aprėptį.
- Šveicarija ir JK nėra ES, todėl jų amžiaus duomenų nėra (JK dar patikrinsime vienu bandomuoju kvietimu, kai bus tokenas).
- API negrąžina landing puslapio adreso, tik domeną iš reklamos teksto.
- Raktažodžių paieška plati, todėl tarp rezultatų bus ir ne web2app reklamuotojų. Juos atsijosime vėliau.
