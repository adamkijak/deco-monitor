# Sieć domowa (dawniej Deco Monitor)

Monitoring domowej sieci TP-Link Deco w Home Assistant. Dodatek zbiera dane z kilku źródeł
i składa je w jeden obraz tego, co się dzieje w sieci:

| źródło | co daje | jak często |
|---|---|---|
| **syslog głównego Deco** (to samo co „Eksportuj log” w panelu WWW) | archiwum logów na dysku + rozpoznane zdarzenia | co 10 s |
| **syslog satelitów** (ten sam eksport, z każdej satelity, która go udostępnia) | osobne archiwum logu każdej satelity | co 5 min |
| **lokalne API Deco** | węzły mesh: online, kabel/radio, sygnał, prędkość kabla do satelity; WAN, CPU/RAM, liczba klientów | co 30 s |
| **switch TP-Link Easy Smart** (TL-SG108E, TL-SG105E…) | link i prędkość portów, ruch, błędy RX, wykrywanie restartu | co 10 s |
| **adapter MoCA** (MaxLinear, np. Kiwee KB-M3-02) | łącze, PHY rate między adapterami, błędy ramek portu Ethernet, ping | co 60 s (PHY co 5 min) |
| **logi innych urządzeń** (router, modem zapasowy, koordynator Zigbee) | archiwum i zdarzenia według własnych reguł | od razu, przysyła je rsyslog |
| **ping** | internet, główne Deco, switch i każda satelita: dostępność, opóźnienie, strata | co 2 s |

Router trzyma w pamięci tylko ~10 minut logu – dodatek zapisuje go na stałe
(`/share/deco_monitor/logs/deco-RRRR-MM-DD.log`, domyślnie 30 dni).

Logi satelit trafiają do `deco-<satelita>-RRRR-MM-DD.log` (np. `deco-kitchen-2026-11-07.log`), w panelu – wybór
źródła w zakładce **Logi**. Satelity przyjmują to samo hasło administratora. Starsze modele (np. M4R) mają panel
tylko po HTTP – dodatek próbuje najpierw HTTP, potem HTTPS ze starym TLS; hasło i tak jest wysyłane zaszyfrowane
(RSA + AES, jak w aplikacji). Niektóre satelity (np. M3W z firmware 1.0.x) odrzucają logowanie – wtedy w statusie
monitora jest „brak dostępu”, a dodatek próbuje ponownie co 6 h. Bufor satelity jest mały (~40 minut przy
ruchliwym 2,4 GHz, ~20 minut w X50), dlatego nie ustawiaj odstępu dłuższego niż ~10 min. Log X50 jest duży
(~40–70 MB na dobę), więc logi satelit mają osobną, krótszą retencję (`satellite_log_retention_days`, domyślnie 7 dni).

## Rozpoznawane zdarzenia

| zdarzenie | wpis w logu Deco |
|---|---|
| Kabel WAN: brak linku / link przywrócony | `netifd: Network device 'br-wan' link is down/up` |
| Internet offline / online | `conn-indicator: Connectivity changed` |
| Deco wyrzuciło wszystkich klientów WiFi | `smartip: [lan] disconnect wifi(lan) wifi client!!` (przy zmianie DNS) |
| Reset portów Ethernet | `smartip: [lan] ##### disconnect eth port N` |
| Restart serwera DHCP sieci lokalnej | `smartip: [lan] kill process udhcpd` |
| Przełączenie WAN → LTE i z powrotem | `mobile_backup: ewan_disconnect / ewan_recovered` |
| Satelita na kablu przeszła na radio (i wróciła) | `hostapd: AP-STA-CONNECTED` z adresem satelity |
| Główne Deco nie może połączyć się z satelitą | `ssh_connect: Timeout connecting to …` |
| Masowe rozłączenia WiFi (≥ 5 różnych urządzeń w minutę) – z listą urządzeń | `AP-STA-DISCONNECTED` |
| Niestabilne urządzenie WiFi (≥ 4 rozłączenia w 10 min) | `AP-STA-DISCONNECTED` |
| Restart Deco | start syslogd |

Do tego zdarzenia z innych źródeł: brak pingu i powrót (z czasem zaniku), utrata linku na porcie switcha,
restart switcha (wyzerowane liczniki), węzeł offline, zmiana połączenia węzła.
Gdy główne Deco zgłasza węzeł jako offline, a ping do niego działa, zdarzenie ma wagę „ostrzeżenie”
(„Deco główne straciło z nim kontakt (ruch działa)”) i nie otwiera incydentu.

### Incydenty

Każdy problem otwiera **incydent**, a kolejne sygnały do niego dołączają. Incydent zamyka się, gdy wszystkie
pingi odpowiadają i przez ~35 s nie przyszło nic nowego (incydent z węzłem offline trwa co najmniej do
jego powrotu). Wtedy powstaje jedno podsumowanie, np.:

> 17:09:34 Zanik kabla WAN, 31 s; restart DHCP LAN ×1; na radiu: bedroom; brak pingu: Google DNS, Cloudflare

Podsumowanie trafia do `sensor.deco_monitor_ostatni_incydent` (w atrybutach: oś czasu, rozłączone urządzenia
WiFi z informacją, czy i kiedy wróciły, oraz 40 linii logu Deco z tego okresu), do encji zdarzeń
(`event_type: incident`) i do panelu dodatku – tam z pełnym logiem okresu incydentu.

Rozłączenia WiFi są rozpoznawane jako zdarzenia tylko dla urządzeń połączonych z **głównym** Deco. Logi satelit
są archiwizowane (patrz wyżej), ale jeszcze nie analizowane.

Zdarzenia z logu docierają do HA z opóźnieniem ~15 s (co tyle pobierany jest log), ale **z zachowaniem
odstępów czasowych** – 8-sekundowy zanik kabla jest na osi czasu widoczny jako 8 s. Dokładny czas z routera
jest w atrybucie `czas`.

## Wymagania

1. **Broker MQTT** – dodatek *Mosquitto broker* + integracja MQTT (dodatek sam pobiera dane logowania).
2. Opcjonalnie, dla ładniejszego pulpitu HA: z **HACS** karty **Mushroom** i **ApexCharts Card**
   (panel dodatku ich nie potrzebuje).

## Instalacja

Ustawienia → Dodatki → Sklep z dodatkami → ⋮ → Repozytoria → dodaj
`https://github.com/adamkijak/deco-monitor` → **Deco Monitor** → Instaluj.

W zakładce **Konfiguracja** wpisz co najmniej `deco_password` (i `switch_password`, jeśli masz switch),
potem Uruchom. Jeśli używasz starego dodatku *Deco Syslog Bridge* – odinstaluj go (robi to samo, gorzej).

## Opcje

| opcja | znaczenie |
|---|---|
| `deco_host`, `deco_password` | IP głównego Deco i hasło administratora (to samo co w aplikacji Deco). |
| `syslog_interval` | Co ile sekund pobierać log (każde pobranie to przebudowa eksportu na routerze – nie schodź poniżej 5). |
| `api_interval` | Co ile sekund odpytywać API Deco o węzły, WAN, CPU/RAM i klientów. |
| `switch_host`, `switch_username`, `switch_password` | Switch Easy Smart. Puste hasło = bez switcha. Tylko odczyt. |
| `switch_interval` | Co ile sekund czytać porty (serwer WWW switcha jest słaby – 10 s to rozsądne minimum). |
| `switch_port_names` | Opisy portów 1–8 (np. `Deco Poddasze`, `bedroom`, `TV`) – w zdarzeniach i na dashboardzie. |
| `hex_host`, `hex_username`, `hex_password` | Router MikroTik z RouterOS 7 (REST przez HTTP). Pusty host = bez routera. Tylko odczyt, konto: niżej „Router MikroTik”. |
| `hex_name`, `hex_interval` | Nazwa na mapie; co ile sekund czytać stan (domyślnie 10). Port switcha opisany tą samą nazwą jest na mapie portem do routera. |
| `hex_wan` | Łącza internetu `interfejs=nazwa`, pierwsze = główne (np. `ether3=Światłowód`, `ether4=Zapas 4G`). |
| `backup_used`, `backup_limit_gb` | Pakiet danych łącza zapasowego w „Statystykach”: szablon HA zwracający zużyte GB (np. `{{ states('sensor.modem_dane') }}`) i wielkość pakietu w GB. |
| `log_from`, `log_sources`, `log_events` | Logi innych urządzeń, niżej „Logi innych urządzeń”. |
| `map_nodes` | Elementy mapy pod switchem, niżej „Mapa”. Puste = same węzły Deco. |
| `map_details` | Wartości z HA na mapie, niżej „Mapa”. |
| `device_names` | Nazwy urządzeń: `adres IP=nazwa` albo `MAC=nazwa` (MAC dla urządzeń ze zmiennym adresem). Bez wpisu: nazwa z Deco, potem opis dzierżawy z routera i nazwa, którą podaje urządzenie. |
| `moca_host`, `moca_username`, `moca_password` | Panel adaptera MoCA (Kiwee: 192.168.144.200, `admin`/`maxlinear`). Pusty host = bez MoCA. Tylko odczyt. Kilka adapterów: adresy po przecinku (`192.168.144.200, 192.168.144.201`); pierwszy daje stan sieci i PHY, z każdego są liczniki jego portu Ethernet i ping. Fabrycznie wszystkie Kiwee mają 192.168.144.200 i odpowiada tylko jeden, więc drugiemu trzeba zmienić adres w panelu (Device Setup, Static IP) i zrestartować go. |
| `moca_interval`, `moca_phy_min` | Co ile sekund czytać stan; próg PHY (Mb/s), poniżej którego jest ostrzeżenie. |
| `moca_err_warn` | Próg ostrzeżenia o błędnych ramkach portu Ethernet adaptera: tyle błędnych i odrzuconych ramek w 15 min (domyślnie 10). Mniej = jedno podsumowanie na godzinę jako informacja. `1` = ostrzeżenie przy każdej błędnej ramce. |
| `moca_names` | Nazwy adapterów: `MAC=nazwa` (np. `fc:d2:b6:75:1b:9d=poddasze`). Bez nazwy: ostatnie 4 znaki MAC. |
| `moca_address_service` | Usługa HA, która dodaje HAOS adres w podsieci adaptera (np. `shell_command.moca_adres` z `ip addr add 192.168.144.11/24 dev enp6s18`). Wywoływana, gdy adapter nie odpowiada. |
| `ping_interval` | Co ile sekund pingować (zanik = 2 kolejne pingi bez odpowiedzi). |
| `ping_targets` | Cele pingu: `name`, `host`, `kind` (`internet` / `local` / `mesh`). |
| `ping_mesh_nodes` | Automatycznie pinguj wszystkie satelity Deco (adresy z API). |
| `satellite_syslog` | Archiwizuj też logi satelit (każdej, która je udostępnia). |
| `satellite_syslog_interval` | Co ile sekund pobierać log satelity (60–1800, domyślnie 300). |
| `satellite_log_retention_days` | Ile dni trzymać logi satelit (domyślnie 7). X50 zapisuje ~40–70 MB logu na dobę. |
| `log_retention_days` | Ile dni trzymać archiwum logów i historii pomiarów. |
| `presence` | Nazwy klientów z listy Deco (np. `OnePlus-13`), dla których tworzyć tracker obecności. Bez rozróżniania wielkości liter. |
| `presence_away_minutes` | Po ilu minutach nieobecności na liście klientów tracker przechodzi w `not_home` (domyślnie 5). Wcześniej dodatek pinguje ostatni IP telefonu i przy odpowiedzi czeka kolejne tyle samo (najwyżej 30 min od ostatniego widzenia na liście). |
| `presence_night` | Nazwy z `presence`, dla których w nocy zakładamy obecność: telefon, który był `home`, zostaje `home` do końca okna `presence_night_hours`, nawet gdy zniknie z listy i nie odpowiada na ping (uśpiony telefon potrafi wyłączyć WiFi na ponad godzinę). Przyjście w nocy działa normalnie, a kto wieczorem był `not_home`, ten nim zostaje. Atrybut `noc_zakladamy_dom` pokazuje, że stan wynika z tej reguły. |
| `presence_night_hours` | Okno nocy dla `presence_night`, czas lokalny, `HH:MM-HH:MM` (domyślnie `23:00-07:00`). |
| `auto_dashboard` | Sam twórz i aktualizuj pulpit „Sieć Deco” w HA. |
| `mqtt_*` | Tylko gdy broker MQTT nie jest dodatkiem HA. |

### Router MikroTik

Konto tylko do odczytu, dozwolone wyłącznie z adresu Home Assistant (w terminalu routera):

```
/user group add name=podglad policy=read,api,rest-api
/user add name=ha-podglad group=podglad address=<IP Home Assistant>/32 password="<długie losowe hasło>"
```

Z takim kontem zmiana ustawień jest niemożliwa. REST działa tu po HTTP (usługa `www`), więc hasło idzie siecią
lokalną otwartym tekstem: nie używaj hasła z innego konta.

### Logi innych urządzeń

Router, modem albo koordynator Zigbee umieją zwykle wysyłać syslog na jeden adres. Dodatek przyjmuje takie logi od
komputera z rsyslogiem, po TCP, w postaci `<czas ISO 8601> <adres urządzenia> <treść>`, po jednej linii:

```
# /etc/rsyslog.d/…: w zestawie reguł, który odbiera syslog urządzeń
template(name="panel" type="string" string="%timegenerated:::date-rfc3339% %fromhost-ip% %syslogtag%%msg:::sp-if-no-1st-sp%%msg:::drop-last-lf%\n")
action(type="omfwd" target="<IP Home Assistant>" port="5514" protocol="tcp" template="panel"
       ResendLastMSGOnReconnect="on" KeepAlive="on" action.resumeRetryCount="-1"
       queue.type="LinkedList" queue.filename="panel" queue.maxDiskSpace="20m" queue.saveOnShutdown="on" queue.timeoutEnqueue="0")
```

W dodatku: **Konfiguracja → Sieć**, port hosta `5514`, i opcje:

```yaml
log_from:                     # stąd przyjmujemy połączenia (adres komputera z rsyslogiem); puste = odbiór wyłączony
  - 192.168.1.10
log_sources:                  # adres urządzenia=nazwa; ta sama nazwa co na mapie daje tam przycisk „Pokaż log”
  - 192.168.1.1=Router
log_events:                   # linia logu -> zdarzenie; dla linii liczy się pierwsza pasująca reguła
  - source: Router
    match: 'ether3 link down'
    event: wan_link_down
    severity: problem
    text: "Światłowód: brak linku"
  - source: Router
    match: 'unknown dhcp server, mac (?P<mac>\S+), ip (?P<ip>\S+)'
    event: rogue_dhcp
    severity: problem
    text: "Obcy serwer DHCP: {ip} ({mac})"
```

- `match` to wyrażenie regularne (Python), a `{nazwa}` w `text` to grupa `(?P<nazwa>…)`.
- `severity: problem` otwiera incydent, `warning` jest kropką na osi czasu, `info` tylko wpisem na liście.
- Typy z własnym pasem na osi: `wan_link_down`/`wan_link_up`, `failover_to_mobile`/`failover_to_wan` (praca na zapasie),
  `backup_down`/`backup_up` (zapas nie odpowiada). Grupa `dane` w `failover_to_wan` trafia do podsumowania incydentu.
  Inne nazwy typów są dowolne.
- Gdy to samo zgłosi log routera i odczyt REST, zdarzenie jest jedno.
- Linie starsze niż 2 min (np. dosłane po przerwie) trafiają do archiwum i na oś, ale nie otwierają incydentu.
  Linie wysłane drugi raz są pomijane, więc archiwum można dosłać ponownie.
- Hasła, tokeny, ID webhooków i ciągi liter z cyframi od 32 znaków są przed zapisem zasłaniane (`***`).
- Archiwum: `/share/deco_monitor/logs/deco-<źródło>-RRRR-MM-DD.log`, tak długo jak log głównego Deco.

### Mapa

`map_nodes`: kolejność pięter = kolejność pierwszego wystąpienia `floor`, od góry.

```yaml
map_nodes:
  - name: Poddasze          # krótka nazwa na mapie
    title: Deco Poddasze    # pełna nazwa w szczegółach
    floor: Poddasze
    port: 1                 # port switcha
    deco: Poddasze          # nazwa węzła w aplikacji Deco
  - name: NAS
    floor: Poddasze
    port: 2
  - name: Salon
    floor: Parter
    parent: Poddasze        # podłączony do innego elementu zamiast do switcha
    deco: living_room
    wired: true             # powinien być na kablu: ostrzeżenie, gdy przejdzie na radio
```

`moca: true` oznacza adapter MoCA (dane z opcji `moca_*`).

`map_details`: `node` to nazwa z `map_nodes`, z `hex_wan`, `hex_name` albo `Switch`, a `value` to tekst lub szablon
HA. Puste, `unknown` i `unavailable` są pomijane. Specjalne `label`: `@podpis` = druga linia na mapie, `@stan` =
sprawdzenie (`True` / `False`; `False` oznacza element jako niedziałający).

```yaml
map_details:
  - node: NAS
    label: "@stan"
    value: "{{ is_state('binary_sensor.nas', 'on') }}"
  - node: NAS
    label: Dysk
    value: "{{ states('sensor.nas_dysk') }}%"
```

## Encje

Wszystkie należą do urządzenia **Deco Monitor** i mają prefiks `deco_monitor_`, m.in.:

- `binary_sensor.deco_monitor_internet`, `…_kabel_wan`, `…_trwa_incydent`
- `sensor.deco_monitor_ostatni_incydent`, `…_ostatnie_zdarzenie`, `event.deco_monitor_zdarzenia`
- dla każdego węzła: `sensor.deco_monitor_<węzeł>_polaczenie` (kabel / radio 5 GHz…), `binary_sensor…_<węzeł>_online`,
  `…_<węzeł>_backhaul_radiowy`, `sensor…_<węzeł>_sygnal`
- dla każdego celu pingu: `binary_sensor.deco_monitor_ping_<cel>`, `sensor…_ping_<cel>_opoznienie`, `…_strata`
- dla portów switcha: `sensor.deco_monitor_switch_port_N`, `…_link`, `…_bledy_rx`, `…_ruch`
- liczniki (rosnące, do statystyk dziennych): zaniki kabla WAN, zaniki internetu, wyrzucenia klientów, restarty
  DHCP, utraty kabla satelit, rozłączenia WiFi, incydenty, zaniki ping, utraty linku na switchu…
- `sensor.deco_monitor_cpu_deco`, `…_ram_deco`, `…_adres_ip_wan`, `…_klienci_wifi`, `…_klienci_przewodowi`
- dla każdej nazwy z `presence`: `device_tracker.deco_monitor_obecnosc_<nazwa>` (`home` / `not_home`,
  `source_type: router`), w atrybutach IP, MAC, pasmo, a gdy telefonu nie ma na liście, czas ostatniego widzenia. Tracker dopasowuje telefon po nazwie,
  nie po MAC, bo Android zmienia losowy MAC po „zapomnij sieć”. Dodaj go do osoby w HA (Ustawienia → Osoby).

**Recorder:** `sensor.deco_monitor_log_ostatnie_linie` ma w atrybutach 40 ostatnich linii logu i zmienia się co
10 s. Żeby nie puchła baza, wyklucz go w `configuration.yaml`:

```yaml
recorder:
  exclude:
    entities:
      - sensor.deco_monitor_log_ostatnie_linie
```

## Wizualizacja

Dwa miejsca, oba pojawiają się same po starcie dodatku:

**1. Panel „Sieć domowa” w pasku bocznym** – działa od razu, bez HACS:

- **Mapa**: cała sieć według pięter, aktywne łącze internetu, stan i szczegóły każdego elementu, urządzenia przy
  węzłach Deco (kabel = linia ciągła, radio = kropki, kolor = stan).
- **Urządzenia**: wszystkie urządzenia z miejscem, pasmem, ruchem teraz i czasem ostatniego kontaktu. Pełna lista wymaga
  routera MikroTik (bez niego są tylko klienci Deco). „Kabel do switcha” to urządzenie, z którym router stale rozmawia,
  a Deco go nigdy nie widziało; po instalacji ustala się to po ok. 15 min.
- **Statystyki**: kafelki stanu (internet, kabel WAN, incydenty dziś, ping, obciążenie Deco), ruch przez łącza internetu,
  dane dzień po dniu, pakiet łącza zapasowego, procesor i temperatura routera, opóźnienie ping
  z podglądem wartości pod kursorem, strata pakietów, CPU/RAM Deco, liczba klientów, problemy dzień po dniu (14 dni).
- **Incydenty**: **oś czasu** całej sieci (1 h / 6 h / 24 h / 7 dni / 30 dni) z pasami dla internetu, kabla, łącza zapasowego,
  każdego pingu, każdej satelity i portów switcha: zielony = działa, czerwony = zanik, pomarańczowy = praca awaryjna
  (np. satelita na radiu zamiast kabla). Pod nią lista incydentów, każdy z powiększoną osią i logami wszystkich
  urządzeń z tego czasu, albo wszystkie zdarzenia (filtr, wyszukiwanie).
- **Logi**: archiwum Deco, satelit i innych urządzeń (wybór urządzenia i dnia, wyszukiwanie, pobieranie pliku).

Historia pomiarów do wykresów zapisuje się co 30 s w `/share/deco_monitor/metrics/` – wykresy zapełniają się
od chwili instalacji.

**2. Pulpit „Sieć Deco” w Home Assistant** – dodatek tworzy go sam (opcja `auto_dashboard`, domyślnie włączona):

- z kartami **Mushroom** i **ApexCharts Card**, jeśli są zainstalowane z HACS,
- w przeciwnym razie z kartami wbudowanymi HA (bez czerwonych błędów „Custom element doesn't exist”);
  po doinstalowaniu kart z HACS pulpit sam przełączy się na ładniejszą wersję (sprawdza co godzinę).

Jeśli zmienisz pulpit ręcznie, dodatek go już nie nadpisze. Żeby wrócić do wersji z dodatku – usuń pulpit
(Ustawienia → Pulpity), a dodatek utworzy go od nowa w ciągu godziny (albo po restarcie dodatku).

Ten sam pulpit jest też w plikach `/share/deco_monitor/dashboard.yaml` (HACS) i `dashboard-wbudowane.yaml` –
do ręcznego wklejenia w edytorze kodu pulpitu.

## Powiadomienia

Przykład automatyzacji – powiadomienie po każdym incydencie:

```yaml
alias: Sieć – incydent
triggers:
  - trigger: state
    entity_id: event.deco_monitor_zdarzenia
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.event_type == 'incident' }}"
actions:
  - action: notify.notify
    data:
      title: Sieć Deco
      message: "{{ trigger.to_state.attributes.message }}"
```

## Uwagi

- **Ping do switcha ≠ szybkość sieci.** Na ping do adresu switcha Easy Smart odpowiada jego mały procesor
  zarządzający (ten sam, który obsługuje panel WWW). Pojedyncze 20–200 ms to zwykle zajęty procesor, np. ktoś ma
  otwarty panel switcha. Przesyłanie danych robi osobny układ sprzętowy – o stanie sieci za switchem lepiej świadczy
  ping do urządzenia podłączonego do niego kablem. Dodatek nie mierzy switcha w trakcie własnych odczytów panelu.

- Integracja [tplink_deco](https://github.com/amosyuen/ha-tplink-deco) i ten dodatek logują się do Deco jako ten
  sam administrator. Deco czasem unieważnia wtedy starszą sesję – oba same logują się ponownie. Gdy w logu dodatku
  często widać „Błąd API”, zwiększ `api_interval` albo interwał odświeżania integracji.
- Reguły rozpoznawania zdarzeń powstały na Deco X50-4G (fw 1.2.0) i X50 (fw 1.8.0). Inne modele mogą pisać
  w logu inaczej – archiwum i tak zapisuje wszystko.
