# AKB EBICS: sicherer Tagesabruf und beleggestützte automatische Buchung

Der Scheduler-Einstieg `erpnextswiss.erpnextswiss.ebics.sync` verwendet ab dieser
Version `ebics_automation`. Auch der manuelle H005-Abruf delegiert an diesen
abgesicherten Pfad. Legacy-Importer dürfen nicht direkt als Tagesjob laufen.

## Aktivierung

1. Bankseitige Freigabe, HPB und Schluesselaktivierung am konkreten Teilnehmer
   pruefen. Der Fingerabdruck der Bank-Authentifizierungs- und
   Verschluesselungsschluessel soll unabhaengig bestaetigt werden; eine bewusste
   Ausnahme ist gesondert zu dokumentieren.
2. In der **Site-Konfiguration**, nie im Repository, die exakten ERP-Bankkonten
   binden: `ebics_auto_accounts = {"version": 1, "bindings": {"<Connection-Name>":
   ["<CHF-Bankkonto>", "<EUR-Bankkonto>"]}}`. Fehlende, doppelte, deaktivierte
   oder fremde Konten blockieren den Abruf. Kein Konto wird aus einer Bankdatei
   als berechtigtes Ziel abgeleitet.
3. Ein Test auf dem isolierten Test-Site muss Migration, Download-Archiv,
   Bankquittung, Wiederanlauf, doppelte Transaktionen und mindestens je eine
   passende und unpassende Bankzeile abdecken. Die Tests duerfen keine echten
   Bank- oder Finanzdaten schreiben.
4. Produktionsbackup der Datenbank und des persistenten `sites`-Volumes pruefen.
   Erst danach `enable_sync` fuer die aktivierte H005/CH-Verbindung mit
   `statement_btf_version=08` setzen. Ein kontrollierter Einzelabruf und die
   Kontrolle der Buchungsbelege gehen dem unbeaufsichtigten Tageslauf voraus.

## Empfangs- und Buchungsgrenzen

- BTD/EOP/CH/ZIP/camt.053.001.04 oder .08 entsprechend der Verbindung:
  maximal 14 aktuell bereitstehende Pakete pro Lauf, ohne Datumsbereich.
  Datei-Hashes verhindern die erneute Verarbeitung identischer Auszüge.
- Vom Python-SDK gelieferte XML-Inhalte werden als UTF-8 in einem
  `EBICS Download`-Datensatz gespeichert. Das JSON-Envelope und sein SHA-256
  werden nach einem ERP-Commit rueckgelesen. Erst dann geht die EBICS-Quittung
  an die Bank. Der SDK-seitig entpackte XML-Inhalt ist erhalten; dessen urspruengliche
  Bytekodierung und das urspruengliche
  Bank-ZIP ist **nicht** Teil dieses Legacy-SDK-Pfads. Der gesonderte PHP-Gateway
  bleibt fuer den bytegenauen Original-ZIP-Empfang das langfristige Ziel.
- Ein offener Bank-Receipt wird vor einem neuen Download erneut quittiert.
  Scheitert der Receipt oder ist dessen Zustand unklar, erfolgt kein zweiter
  automatischer Abruf. Datensaetze mit `ack_state=Pending` erfordern Sichtung.
- Vor der Quittung werden **alle** XML-Dateien gegen das vorhandene camt-Schema
  und die explizit gebundenen Konten geprueft. Ungueltige oder uebergrosse
  Dateien werden nicht positiv quittiert.
- Eine Zahlung wird nur fuer einen einzelnen, gebuchten, nicht stornierten
  Bankeintrag mit stimmiger Auszugsbilanz und genau einem Kandidaten gebucht.
  Dieser Kandidat darf eine oder mehrere eingereichte Rechnungen derselben
  Firma, Partei und Waehrung enthalten. Jede Rechnungsreferenz muss im
  Banktext nachweisbar genannt sein und die Summe aller offenen Betraege muss
  dem Bankbetrag exakt entsprechen. Nur bei genau einer Ausgangsrechnung ist
  alternativ das unten beschriebene vertragliche Skonto zulaessig.
  Einzeltransaktionsreferenzen aus validiertem XML und die dokumentierte
  Gruppenreferenz mit Suffix `-1` werden bei genau einer Einzelposition erkannt.
  Eine Kontonummer allein ist keine eindeutige Zahlungsreferenz.
  Es gibt keinen pauschalen Kurs-/Rundungs-Differenzausgleich. Nicht vollstaendig
  referenzierte Sammelbuchungen, Spesen, Lohn, mehrdeutige Treffer und alle
  Fehler bleiben zur Pruefung.
- Es wird **kein** pain.001 versandt und kein Zahlungsvorschlag freigegeben.

## Native Bankbewegungen und historische Übernahme

Jeder sicher identifizierte, gebuchte `Ntry` eines bestätigten CHF- oder
EUR-Auszugs wird zusätzlich als native `Bank Transaction` gespiegelt. Der
Spiegel übernimmt Firmenbankkonto, Währung, Buchungsdatum und genau eine
Einzahlungs- oder Auszahlungsseite. Er erzeugt weder `GL Entry` noch
`Payment Entry` und setzt ohne native Zuordnung keinen künstlichen Status
`Reconciled`.

Die fachliche Identität stammt ausschliesslich aus einer eindeutigen
bankseitigen Referenz. Ein einzelner UETR sowie eindeutige Detail-Account-Service-,
Account-Service- und Transaktionsreferenzen werden gemeinsam auf dieselbe native
Bewegung gebunden. `EntryRef` ist dagegen nur innerhalb des jeweiligen
Bank-/Statement-Kontexts belastbar und wird nicht als dauerhafter Alias verwendet;
die AKB darf denselben Wert für verschiedene Bewegungen wiederverwenden.
`PmtInfId` bezeichnet eine Zahlungsgruppe und wird ebenfalls nicht verwendet.
Betrag, Datum oder Gegenpartei allein werden nie als Identität erfunden. Eine
gleiche Bank-ID mit geändertem Betrag, Datum, Richtung oder Konto bleibt zur
Prüfung. Dadurch überlappen camt.053 und camt.054 nicht doppelt, sofern sie die
gleiche belastbare Bank-ID führen. Die ursprüngliche Bewegungs-ID bleibt auch
bei einer später ergänzten UETR erhalten. Die unveränderliche Tabelle
`EBICS Movement Alias` bindet jede konten- und währungsgebundene Referenz über
einen eindeutigen Datenbankschlüssel an genau eine Bewegung. Der Inhalts-Hash
enthält keine wechselnde bevorzugte Referenz. Bereits mit dem früheren
referenzabhängigen Hash markierte Zeilen werden bei Abweichung zur Prüfung
gestellt; sie werden weder still ummarkiert noch nochmals angelegt.
Jede Quellposition wird im bestätigten
`EBICS Download` mit Datei-, Statement-, Entry-Hash und nativer
Bankbewegungsnummer protokolliert.

Bestehende native Bankbewegungen werden nur übernommen, wenn Konto, Währung,
Datum, Betrag, Richtung **und** Bankreferenz exakt stimmen. Eine nur ähnlich
aussehende historische CHF-Zeile blockiert die automatische Übernahme, statt
eine Dublette zu erzeugen. Die Funktion
`mirror_historical_bank_movements(connection_name)` ist standardmässig ein
reiner Dry-Run. `apply=True` wird vollständig verweigert, solange der Plan auch
nur einen ungeklärten Eintrag enthält. Der anschliessende Apply-Lauf prüft alle
Identitäten erneut und schreibt atomar; bei Fehler wird der gesamte Backfill
zurückgerollt. Hauptbuch, `Payment Entry` und Bankprovider bleiben unverändert.
Ein bereits eingereichter, erneut exakt nachgewiesener Zahlungsbeleg darf dabei
idempotent mit der nativen `Bank Transaction` verknüpft werden; es entsteht
weder ein zweiter Zahlungsbeleg noch ein `GL Entry`.

Für die gezielte Übernahme übergibt der Betreiber `bank_account` mit dem exakten
Firmenbankkonto oder `download_names` mit höchstens 100 expliziten
`EBICS Download`-Namen. Der Probelauf liefert `plan_sha256`, den der gezielte
Schreibschritt als `expected_plan_sha256` voraussetzt. Ein fehlender, zusätzlicher
oder zwischenzeitlich veränderter Download bricht den Lauf ab. Quellpositionen
anderer Konten beziehungsweise Downloads bleiben im bestehenden Empfangsnachweis
erhalten.

Der Schreibpfad sperrt das Firmenbankkonto unabhängig von der EBICS-Verbindung
und liest Referenzen und Bewegungen danach mit aktuellen Zeilensperren erneut.
Vor einer Altübernahme müssen zusätzlich sämtliche zuvor gelesenen nativen
Referenzen, Firma, Status, Bewegungs-ID, Inhalts-Hash, Herkunft und Änderungszeit
unverändert sein. Ein anderer Bearbeiter darf nicht überschrieben werden.
Auch eine noch unmarkierte, früher stornierte Altzeile sperrt die erneute
Übernahme ihrer Bankreferenz; eine andere Referenz mit gleichem Datum und Betrag
bleibt eine eigenständige Bewegung. Stornierungen werden nicht still aufgehoben.

Die neue Tabelle und ihre Leserechte werden regulär mit der App migriert; die
bestehenden 45 Custom-Field-Definitionen bleiben unverändert. Lokale
Verhaltenstests: `python -I -S -B scripts/test_ebics_movement_offline.py`.
Der vollständige Offline-Adapterlauf bleibt `scripts/test_ebics_reader_offline.py`.
Native Abnahme ist ein eigener Schritt auf einem pausierten, isolierten Restore:
`scripts/ebics_movement_native_check.py` prüft echte Insert/Submit-, Unique- und
Unveränderlichkeitsregeln sowie zwei unabhängige SQL-Sitzungen (gleichzeitiger
Import und veraltete Repeatable-Read-Altübernahme). Synthetische Daten werden
vollständig entfernt und Banktabellen sowie Finanzdaten mit Hashes verglichen.
Die vier zwingenden nativen Fälle liegen in `native_ebics_movement_cases.py`,
werden ausschliesslich explizit geladen und dürfen weder übersprungen werden
noch die allgemeine Testsuche an einer anders benannten Testsite blockieren.
Mit `--archive-connection` und `--expected-eur-evidence` wird zusätzlich der
genau gepinnte Nachweis der fünf archivierten EUR-Positionen geprüft, das Archiv
im Restore übernommen und erneut abgespielt. Ohne diesen Teil meldet der Lauf
ausdrücklich `SYNTHETIC_PASS_ARCHIVE_NOT_RUN`. Er ist keine Produktionsfreigabe;
Produktivmigration, freigegebener Backfill und Sichtprüfung bleiben notwendig.

## Vertragliches Skonto und Wiederprüfung

Für Ausgangsrechnungen wird Skonto nur erkannt, wenn die gesamte Rechnung
noch offen ist, genau eine unverbrauchte Zahlungsbedingung vorliegt und das
Bankbuchungsdatum zwischen Rechnungsdatum und Skontofrist liegt. Prozent- und
Festbeträge werden auf Rappen gerundet; der Bankbetrag muss exakt dem
resultierenden Zahlbetrag entsprechen. Ein ähnlich grosser Abzug reicht nicht.
Fremdwährungen, Teilzahlungen, Gutschriften und Lieferantenskonto bleiben in
dieser Ausbaustufe zur Prüfung.

Voraussetzung zum Buchen: `Company.default_discount_account` ist ein aktives
Ertragskonto derselben Firma, Firmen- und Rechnungswährung stimmen überein und
die Site-Konfiguration enthält ausdrücklich `ebics_auto_discount_tax_split: true`.
ERPNext erstellt die native Zahlungsreferenz und teilt den Skonto auf Erlös und
die Steuerkonten der Originalrechnung auf. Allenfalls höchstens zwei Rappen
Differenz zwischen gerundeten Teilbeträgen werden auf das konfigurierte
Rundungskonto gebucht. Die globale Einstellung für manuelle Zahlungen wird nicht
verändert. Ohne gültige Kontierung wird nichts gebucht.

Bestätigte Archive im Status `Review` werden im nächsten Lauf erneut gegen
den aktuellen Rechnungsstand geprüft (zusammen mit `Pending` maximal 100
Archive pro Lauf). Bereits gebuchte Zahlungen bleiben über ihre Referenz
gesperrt. Bereits eingereichte Zahlungen werden nur dann als erledigt gewertet, wenn
Bankkonto, Betrag, Datum und Währung exakt übereinstimmen; ein vorhandener
Entwurf genügt nicht. Der exakt nachgewiesene eingereichte Beleg wird mit einer
noch unzugeordneten, verifizierten nativen Bankbewegung verknüpft. Eine bereits
vollständig reconciliierte native Bewegung wird ohne erneute Buchung als erledigt
erkannt. Falls ein früherer Kontoauszug und der aktuelle
EBICS-Abruf unterschiedliche Referenzen liefern, wird zusätzlich die aus dem
validierten `O/...`-Feld gewonnene E-Banking-Nummer mit der ausdrücklich als
`E-Banking` bezeichneten Nummer in den Zahlungsbemerkungen abgeglichen. Dafür
müssen genau ein Empfänger und genau eine eingereichte Zahlung nachgewiesen
sein. Deren eine oder mehrere vollständig ausgeglichene Rechnungen müssen
derselben Firma, Partei und Währung angehören. Jede Rechnungsreferenz muss auch
im aktuellen Banktext stehen; die Summe der Zuordnungen muss dem Bankbetrag
exakt entsprechen.
Mehrdeutige oder nur ähnlich aussehende Bewegungen bleiben zur Prüfung.
Buchungszähler bleiben bei Wiederholung kumulativ erhalten.

Die native Abnahme `scripts/test_ebics_matching_restore.py` darf ausschliesslich
auf der internen Wegwerf-Site `kt-platform-test.local` ausgeführt werden. Sie
prüft echte Einreichung, offene Posten, Skonto-/Steueraufteilung, ausgeglichene
Hauptbuchzeilen und Wiederholbarkeit; sämtliche Testbuchungen werden zurückgerollt.

## Betrieb und Ruecknahme

`EBICS Download` zeigt Empfangs-, Quittungs- und Buchungsstatus sowie die Anzahl
nativer Bankbewegungen, automatischer Buchungen und Prueffaelle. Fehlerlogs enthalten nur Fehlertypen,
keine Banknutzdaten. Bei Problemen zuerst `enable_sync=0` setzen. Archivierte
Bankdaten und bereits gebuchte `Payment Entry` bleiben bestehen und duerfen
nicht durch ein Code-Rollback automatisch geloescht oder storniert werden.
Unquittierte Downloads und unklare Buchungsbelege sind fachlich einzeln zu
pruefen, bevor der Tageslauf wieder aktiviert wird.
