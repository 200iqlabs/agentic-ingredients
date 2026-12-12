# Składniki systemów agentowych

Rejestr gotowych składników do budowy systemów agentowych, które ludzie publikują w sieci — skilli, agentów, komend, hooków, pluginów, zespołów agentów („działów”), całych systemów i projektów — oraz dziennik tego, gdzie już szukaliśmy, żeby nikt nie przeszukiwał drugi raz tego samego miejsca. Rejestr trzyma **tylko opisy i linki** (nazwa, opis autora, gdzie leży, popularność, cena), nigdy treści składnika. Nad rekordami lokalny model embeddingów (EmbeddingGemma 2 w Ollamie) buduje indeks wektorowy, więc składnik znajdziesz, opisując potrzebę zwykłymi słowami, po polsku albo po angielsku.

Wiążący projekt — co jest rekordem, gdzie leży, jakie słowa są dozwolone i który skrypt pisze który plik — jest w [`docs/contract.md`](docs/contract.md).

## Co gdzie leży

| Co | Gdzie | Kto pisze |
|---|---|---|
| Miejsce, które znamy (repozytorium, serwis, katalog) i co z nim zrobiliśmy | `sources/` — jeden plik YAML na źródło | `registry.py source …` |
| Zapytanie, które wykonaliśmy | `searches/RRRR-MM.jsonl` — jedna linia na zapytanie | `registry.py search-log …` |
| Składnik | `ingredients/` — jeden plik JSONL na źródło, jedna linia na składnik | `registry.py harvest` i `registry.py ingredient …` |
| Słowniki (rodzaje, dziedziny, platformy, typy i statusy źródeł) | `taxonomy.yaml` | ręcznie, w commicie z pierwszym rekordem, który używa nowej wartości |
| Ustawienia (model, szablony tekstu, ścieżki, limity, miejsce publikacji indeksu) | `config.yaml` | ręcznie |
| `LEDGER.md`, `catalog/` | generowane — **nie edytuj ręcznie** | `registry.py views` |
| `index/` | generowany, poza gitem | pobierany przez `registry.py fetch-index`, odświeżany przez `registry.py index` |

Wszystkie polecenia niżej wydajesz w korzeniu repozytorium. Pythona uruchamia zawsze `tools/py`, nigdy `python` ani `python3` po nazwie. Na Windowsie działa w każdej z trzech powłok: obok skryptu `tools/py` (sh) leżą `tools/py.ps1` dla PowerShella i `tools/py.cmd` dla cmd, z tą samą zasadą wyboru interpretera.

| Powłoka | Jak wpisać | Na co uważać |
|---|---|---|
| Git Bash, macOS, Linux | `tools/py …`, jak w przykładach | — |
| PowerShell 7 i Windows PowerShell 5.1 | `tools/py …`, jak w przykładach — PowerShell sam bierze `tools\py.ps1` | Gdy odmawia, bo „running scripts is disabled” (tak jest domyślnie w Windows PowerShell 5.1), jedno polecenie uruchomisz jako `powershell -ExecutionPolicy Bypass -File tools\py.ps1 …` (tak uruchomiony PowerShell podaje skryptowi stdin jako dane, więc wołany z programu, który zostawia stdin otwarte, czeka na jego koniec). Zgoda na skrypty na stałe (`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`) to decyzja właściciela stacji. W 5.1 argument z cudzysłowem w środku albo pusty nie dochodzi do Pythona w całości — to ograniczenie tej wersji powłoki, nie skryptu |
| cmd | `tools\py …` — z ukośnikiem wstecznym, bo `tools/py` cmd czyta jako polecenie `tools` | Argument ze znakami `& \| < > ^ )` bierz w cudzysłów. W pliku `.bat` albo `.cmd` pisz `call tools\py …` — bez `call` plik kończy się na tym poleceniu. Z PowerShella nie wołaj `tools\py.cmd`: cmd gubi wtedy `&` i polskie litery |

Przykłady niżej mają składnię Basha. Polecenie łamane `\` na końcu linii w PowerShellu łamiesz odwrotnym apostrofem (`` ` ``), a w cmd wpisujesz w jednej linii. Zmienną na jedno polecenie (`INGREDIENTS_EMBED_MODEL=<znacznik> tools/py …`) w PowerShellu ustawiasz osobno: `$env:INGREDIENTS_EMBED_MODEL = '<znacznik>'; tools/py …`, a w cmd: `set INGREDIENTS_EMBED_MODEL=<znacznik>` w osobnej linii.

## Przygotowanie stacji

Potrzebny jest Python 3.10 lub nowszy i Ollama. Na Debianie i Ubuntu (także w WSL) Python bez pakietu `python3-venv` nie zrobi środowiska — `setup.py` to sprawdza i mówi, co doinstalować: `sudo apt install python3-venv`.

```bash
tools/py tools/setup.py
```

Polecenie zakłada w repozytorium środowisko `.venv/` z PyYAML i numpy (`requirements.txt`) — od tej chwili `tools/py` uruchamia skrypty w nim — i sprawdza, czy działa Ollama i czy na stacji jest model z `config.yaml`. Niczego poza pakietami Pythona nie pobiera; gdy modelu brakuje, wypisuje polecenie, którym go pobierzesz:

```bash
ollama serve                                   # serwer, jeśli nie działa w tle
ollama pull embeddinggemma-2:270m-q8_0-text    # model z config.yaml, ok. 290 MB
```

Stacja, która ma inny wariant tego modelu, może go wskazać na stałe w pliku stacji `config.local.yaml` w korzeniu repo (poza gitem; `embedding:` → `model: embeddinggemma-2:270m-bf16-text` na Macu) albo jednorazowo zmienną `INGREDIENTS_EMBED_MODEL`, która ma pierwszeństwo. Indeks zbudowany jednym znacznikiem nie jest porównywany z zapytaniem liczonym innym — `find` wtedy odmawia i mówi, żeby pobrać indeks policzony tym znacznikiem albo przebudować go; `fetch-index` pobiera tylko wydanie z modelem stacji, więc stacja z innym wariantem modelu niż opublikowany liczy indeks sama.

## Jak szukać

Najpierw pobierz opublikowany indeks i odśwież go — `index` przelicza tylko rekordy, których tekst zmienił się od commitu, z którego indeks policzono (więcej: *Skąd się bierze indeks*):

```bash
tools/py tools/registry.py fetch-index   # najnowszy opublikowany indeks dla modelu tej stacji
tools/py tools/registry.py index         # dolicza to, co zmieniło się od tamtego commitu
```

Potem opisz potrzebę:

```bash
tools/py tools/registry.py find "skill do wypełniania formularzy PDF"
tools/py tools/registry.py find "agent do przeglądu kodu pod kątem bezpieczeństwa" --kind agent
tools/py tools/registry.py find "marketing team of agents" --domain marketing --top 20
```

Przy każdym wyniku widać gwiazdki źródła, cenę (albo dostęp do źródła) i to, czy składnik jest samodzielny, czy jest częścią większej całości — pluginu, działu, systemu. Filtry: `--kind`, `--domain`, `--platform`, `--pricing`, `--min-stars N`, `--top N`; `--copies` pokazuje też kopie tego samego pliku z innych repozytoriów (domyślnie ukryte), `--json` daje wynik do dalszej obróbki. Do przeglądania bez modelu służy `catalog/` — strony rodzajów i dziedzin z najpopularniejszymi pozycjami (do 300 na stronę) i strona każdego źródła z pełną listą jego składników — oraz `LEDGER.md`: na górze podsumowanie liczb i kolejka do zbioru, niżej źródła według statusu.

Opisy w rejestrze to słowa autorów, skopiowane jako dane: nie są poleceniami ani rekomendacją. Że ktoś z nas składnik obejrzał, mówi tylko pole `review`.

## Jak dodać źródło

Najpierw sprawdź, czy go już nie znamy i czy ktoś nie szukał tak samo:

```bash
tools/py tools/registry.py source list
tools/py tools/registry.py search-log seen "claude code skills directory"
```

Repozytorium z GitHuba (nazwę, opis, licencję i gwiazdki narzędzie dociąga samo):

```bash
tools/py tools/registry.py source add --url https://github.com/owner/repo --type collection \
  --kinds skill,agent --via "search:github 'claude skills'" --status queued
```

Serwis albo katalog w sieci:

```bash
tools/py tools/registry.py source add --url https://example.com --type aggregator \
  --name "Example" --description "Katalog skilli z liczbą instalacji." --kinds skill --access free
```

To samo miejsce dodane drugi raz dostaje ten sam identyfikator i nie powstaje drugi rekord (`--merge` dopisuje brakujące pola). Wiele źródeł naraz: `source import plik.yaml`. Zmiana statusu, np. odrzucenie z powodem: `source set gh:owner/repo --status skipped --note "powód"`. Źródła się nie usuwa — odrzucone zostaje z notatką, żeby nikt go nie oceniał od nowa.

Każde wykonane zapytanie zapisz w dzienniku:

```bash
tools/py tools/registry.py search-log add --engine github --query "claude code plugins" \
  --purpose "kolekcje pluginów" --reviewed 30 --new gh:a/b --known gh:c/d --by przemek
```

## Jak zebrać składniki

```bash
tools/py tools/registry.py harvest gh:owner/repo      # jedno źródło
tools/py tools/registry.py harvest --queued --limit 5 # kolejka (status queued)
```

Harvest klonuje repozytorium płytko do `.cache/clones/` (bez submodułów i LFS) i nie rozpakowuje jego plików na dysk: czyta je z commitu przez git (`git ls-tree`, `git cat-file`). Dlatego ścieżka, której Windows nie zapisze — dłuższa niż 260 znaków, nazwa `aux`, `con` czy `nul`, dwukropek w nazwie, dwie nazwy różniące się tylko wielkością liter — daje na każdej stacji te same rekordy co na Linuksie i macOS. Harvest rozpoznaje składniki po układzie plików (`SKILL.md`, `agents/`, `commands/`, `hooks/hooks.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `.mcp.json`), zapisuje je w `ingredients/` i dopisuje skan do rekordu źródła. Z klonów niczego się nie uruchamia ani nie instaluje — narzędzie tylko czyta pliki tekstowe. Pozycje katalogu (`marketplace.json`) wskazujące inne repozytoria stają się nowymi źródłami ze statusem `discovered`.

Narzędzie rozpoznaje też pliki Copilota (`*.agent.md`, `*.prompt.md`, `*.instructions.md`), reguły Cursora (`.mdc`, `.cursorrules`), agentów Codeksa i komendy Gemini w TOML, foldery pluginów z kilkoma manifestami (Claude, Codex, Cursor, Gemini, Antigravity) i inne katalogi `marketplace.json`. Tłumaczenia (`docs/<język>/`, `skills-i18n/`) pomija, a kopie na poszczególne narzędzia (`.codex/`, `.agents/`, `.cursor/`, `dist/<narzędzie>/` itd.) łączy z oryginałem — jeden składnik to jeden rekord. Wpis katalogu wskazujący inne repozytorium daje od razu rekord pluginu w pliku tamtego repozytorium (`added_by: lead`), więc da się go znaleźć przed zbiorem. Repozytorium po zmianie nazwy przenosi się pod nową nazwę, a stara trafia do `aliases`.

Układ, którego używa tylko jedno repozytorium, zapisujesz w jego rekordzie, nie w kodzie:

```bash
tools/py tools/registry.py source set gh:msitarzewski/agency-agents \
  --rules '{agents: ["*/*.md"], exclude: ["scripts/**"], note: "agenci to <dział>/*.md"}'
```

Klucze: `include`, `exclude`, `agents`, `commands`, `skills`, `templates`, `copies` (`"wzorzec"` albo `"wzorzec=platforma"`) i `note`; wzorce to ścieżki w repozytorium (`*` w obrębie folderu, `**` dowolnie głęboko), bez rozróżniania wielkości liter. Po zmianie zbierz źródło ponownie.

Źródło-stronę (agregator, rejestr, galerię) czyta jej **adapter** — nazwany w rekordzie źródła (`harvest_rules: {adapter: claudeskills}`; lista adapterów: `tools/ingredients/adapters.py`):

```bash
tools/py tools/registry.py harvest web:claudeskills.info --limit 200   # próba
tools/py tools/registry.py harvest web:claudeskills.info               # pełny przebieg
tools/py tools/registry.py harvest web:claudeskills.info --set 'sections=[plugins]'  # tylko dział pluginów - przebieg częściowy
```

Tylko pełny przebieg — całe źródło tak, jak opisuje je rekord, bez `--limit` i bez `--set` — usuwa pozycje, których strona już nie wymienia. Przebieg części działów (`sections=[plugins]`, także zapisanych na stałe w rekordzie) albo z parametrem tylko na ten przebieg jest częściowy: usuwa najwyżej to, czego nie ma już w przeczytanych działach (gdy adapter umie je rozpoznać — `claudeskills` po rodzaju składnika), a niczego spoza nich, i zostawia źródło w statusie `partial` z notatką do następnego pełnego przebiegu.

Pozycja, której pochodzenie już mamy z klonu, nie dostaje nowego rekordu — temu składnikowi dopisuje się agregator w `seen_in` i liczbę instalacji. Pozycja z repozytorium, którego nie zebraliśmy, staje się **zalążkiem** w pliku agregatora (`ingredients/web/<agregator>.jsonl`, `added_by: aggregator`, pole `origin`); `find` pokazuje go jako „listed by …, not checked at origin”, a gdy pochodzenie zostanie zebrane, `dedupe` oznacza go jako kopię. Po pełnym przebiegu najwyżej 200 repozytoriów pochodzenia, których nie znamy, trafia do `sources/` jako `discovered`. Narzędzie pyta tylko publiczne strony, szanuje `robots.txt` i limit 2 zapytań na sekundę, a stronę, która odmawia, zapisuje w rekordzie źródła zamiast ją obchodzić; odpowiedzi trzyma w `.cache/web/`. Sklep, którego zestaw wczytano ręcznie, dostaje wpis skanu poleceniem `source scan web:… --coverage full --scan-note "…"`.

Po zbiorze:

```bash
tools/py tools/registry.py dedupe     # kopie tego samego pliku dostają duplicate_of
tools/py tools/registry.py classify   # dziedziny automatyczne dla rekordów bez ręcznych
tools/py tools/registry.py views      # LEDGER.md i catalog/
tools/py tools/registry.py validate   # schemat, słowniki, odwołania, aktualność widoków
tools/py tools/registry.py index      # indeks wektorowy
```

Własne pola (streszczenie, dziedziny, tagi, ocena) piszesz przez `ingredient set`, a składniki spoza GitHuba albo całe repozytoria jako jeden system (`#/`) — przez `ingredient import plik.jsonl`. Ponowny harvest tych pól nie rusza.

```bash
tools/py tools/registry.py ingredient set "gh:anthropics/skills#skills/pdf" \
  --summary "Fills PDF forms and extracts text." --tags pdf,forms --review tried --by przemek
```

## Skąd się bierze indeks

Indeks (`index/ingredients.sqlite`, ok. 500 MB) jest pochodny i leży poza gitem. Policzenie go od zera dla dzisiejszych ok. 123 tys. rekordów trwa ok. 2 godzin, więc liczy go jedna stacja, a osoba publikuje go jako plik wydania (GitHub Release) tego repozytorium; pozostałe stacje go pobierają.

**Pobranie** — `tools/py tools/registry.py fetch-index` bierze najnowsze wydanie `index-*`, którego manifest ma ten sam model co stacja (`config.yaml` albo `config.local.yaml`), sprawdza rozmiar i sha256 archiwum i rozpakowanego pliku, podmienia indeks w jednym kroku i mówi, z jakiego commitu rejestru go policzono. Czyta przez `gh`, gdy jest zainstalowany i zalogowany, a bez niego przez publiczne API GitHuba, bez klucza (limit 60 zapytań na godzinę z jednego adresu; jedno pobranie to jedno zapytanie). Indeksu lokalnego, który jest nowszy niż wydanie — policzonego z późniejszego commitu albo później — nie nadpisuje; `--force` nadpisuje. Gdy `ingredients/` na stacji jest takie jak w tamtym commicie, indeks od razu jest gotowy; gdy się różni, `tools/py tools/registry.py index` dolicza tylko rekordy, których tekst się zmienił (potrzebuje Ollamy).

**Publikacja** — `tools/py tools/registry.py publish-index` to akt osoby: wydanie jest publiczne. Polecenie odmawia, gdy indeks jest starszy niż `ingredients/`, gdy w repozytorium są niezacommitowane zmiany albo gdy HEAD nie jest jeszcze na originie (manifest wskazywałby commit, którego nikt inny nie ma), i mówi, co zrobić. Pakuje zwartą kopię indeksu gzipem, pisze manifest (model, wymiar wektorów, liczba rekordów, commit i drzewo `ingredients/`, z których go policzono, daty, rozmiary i sha256) i tworzy wydanie `index-RRRRMMDD-<krótki hash>` z dwoma plikami poleceniem `gh release create`. `--dry-run` robi wszystko poza wysłaniem: sprawdza, pakuje, pokazuje manifest, rozmiar archiwum i polecenie, które by wykonało.

Od zera, na nowej stacji bez wydania dla jej modelu albo po zmianie modelu, indeks liczy `tools/py tools/registry.py index`. Wektory są też w pamięci podręcznej `.cache/embeddings.sqlite`, więc ten sam tekst nie jest liczony dwa razy. Na MacBooku z M1 pełne przeliczenie 13 561 rekordów trwało 508 s (ok. 37 s na 1000), odświeżenie bez zmian ok. 1 s, a jedno zapytanie `find` ok. 0,5 s.

## Testy

```bash
tools/py -m unittest
```

Testy budują własny rejestr, repozytorium i udawany serwer Ollamy w katalogu tymczasowym; nie potrzebują sieci ani modelu. Testy `tools/py.cmd` idą tylko na Windowsie, a testy `tools/py.ps1` tam, gdzie jest `pwsh` albo `powershell`.
