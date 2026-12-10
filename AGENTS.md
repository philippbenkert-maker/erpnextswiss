# AGENTS.md

## Verbindliche Regeln für Entwicklung und Abschluss

### Branches und Arbeitskopien

- Der im Repo festgelegte Integrationszweig ist die Basis. Vor Arbeitsbeginn die Referenzen des eigenen Remotes mit `git fetch --prune` aktualisieren und den Ausgangscommit prüfen. Den kanonischen Checkout für Integration und Freigabe sauber halten.
- Pro unabhängigem Auftrag einen benannten Arbeitszweig und einen eigenen Worktree verwenden. Folgearbeit am laufenden Auftrag dort weiterführen. Zusätzliche Integrations- oder Wiederherstellungszweige brauchen einen dokumentierten Zweck und einen Abschluss. Nach einer Integration neue Arbeit vom aktuellen Zielstand beginnen.
- Bei Übergabe den geprüften Stand committen und auf den gleichnamigen eigenen Remote-Zweig übertragen. Festgehaltene oder blockierte Arbeit bekommt einen Verantwortlichen, einen gesicherten Commit, den Blocker und einen nächsten Entscheid im PR oder Auftrag.

### Tests, Integration und Aufräumen

- In der Entwicklung zuerst die betroffenen Verträge und Regressionstests prüfen. Bei Integration und Release alle für das Repo vorgeschriebenen Prüfungen auf dem exakten Zielcommit nachweisen. Builds oder Testergebnisse nur bei identischem Commit und kompatiblen Eingaben, Toolchains und Laufzeitbedingungen wiederverwenden. Repo-spezifische Schutz-, Test- und Freigaberegeln gelten weiter. Vorgeschriebene neue Prüfläufe durchführen.
- Zum Abschluss Zielcommit, Testergebnis und Integrationsnachweis dokumentieren. Bei Squash, Cherry-Pick oder fachlichem Nachfolger den tatsächlich übernommenen Inhalt am aktuellen Branch-Stand prüfen. Branchalter oder ein gepushter Commit genügen als Integrationsnachweis nicht.
- Den abgeschlossenen Aufgaben-Worktree mit Git ohne Erzwingen entfernen und den lokalen sowie eigenen Remote-Aufgabenbranch schliessen, sobald deren letzter Stand nachweislich integriert ist oder eine dokumentierte Einstellung vorliegt und der exakte Stand über eine dauerhaft erreichbare Archiv-Referenz gesichert ist. Vorher auf ungesicherte und unversionierte Dateien, lokale oder exklusive Commits, aktive Builds, andere Arbeitskopien, offene PRs und Release-Abhängigkeiten prüfen. Geschützte, betriebliche und fremde Referenzen behalten. Offene Ausnahmen regelmässig anhand frischer Referenzen prüfen.

### Build-Ausgaben und Speicher

- Generierte Ausgaben in dafür vorgesehenen, taskbezogenen Pfaden ablegen. Nach erfolgreichen Läufen nur benötigte Nachweise behalten und die entbehrlichen Ausgaben entfernen. Fehlgeschlagene Läufe auf relevante Diagnosebelege begrenzen und mit einer Aufbewahrungsfrist versehen. Signierte Pakete, Rollback-Daten und Freigabenachweise gehören in den vorgesehenen Aufbewahrungsort.
- Kompatible Abhängigkeits-Caches gemeinsam verwenden und ihre Grösse begrenzen. Vor grossen Builds den freien Platz prüfen. Bereinigung mit einer Vorschau starten und auf geprüfte, regenerierbare Pfade innerhalb freigegebener Ausgabeverzeichnisse ohne aktive Nutzung begrenzen. Quellen, Nutzerdaten, ungesicherte Arbeit, laufende Tests und Freigabebelege schützen.
