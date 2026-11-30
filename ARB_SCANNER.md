# Arb-Scanner (Kalshi ↔ Polymarket)

`arb_scanner.py` sucht Kontrakt-Paare, die **in jedem Szenario mindestens $1 auszahlen**, aber inkl. Gebühren weniger kosten:

- **Lock:** Ereignis A ist in B enthalten → *B YES + A NO*. Beispiel Tesla–SpaceX: Kalshi „Before Feb 1“ (bindende Vereinbarung) ⊂ Polymarket „by Jan 31“ (Ankündigung reicht).
- **Datums-Leitern:** dieselbe Logik innerhalb eines Marktes („by Jan“ ⊂ „by Feb“). Läuft stündlich über alle offenen Märkte beider Venues.
- **Weich:** Polymarket-NO + Kalshi-YES. Zahlt $1, außer es kommt nur eine unverbindliche Ankündigung. Wird nur im Bericht gezeigt, nicht per Alert.

Gerechnet wird mit dem echten Orderbuch (Depth-Walk), den Taker-Gebühren beider Venues (Kalshi `0.07·p·(1−p)`, Polymarket Tech `0.04·p·(1−p)`), einem Funding-Abschlag für FX/USDC (`costs.funding_cost_pct`, Default 0,5 %) und der Kapitalbindung bis zur Auflösung.

## Einrichtung (einmalig)

1. **Gmail-App-Passwort** erstellen: Google-Konto → Sicherheit → 2-Faktor aktiv → „App-Passwörter“.
2. Im Repo unter **Settings → Secrets and variables → Actions** anlegen:
   - `SMTP_USER`: deine Gmail-Adresse
   - `SMTP_PASS`: das App-Passwort
   - `ALERT_EMAIL_TO`: Empfänger. Der steht absichtlich nicht im Code, weil das Repo öffentlich ist.
3. **Actions → arb-scanner → Run workflow** einmal manuell starten. Du bekommst dann den vollständigen Bericht mit Cut-offs und Orderbuch-Tiefe.

## Zeitplan

| Was | Wann |
|---|---|
| Konfigurierte Paare (Tesla–SpaceX) | alle 10 Min. (GitHub verzögert Cron oft um 5–15 Min.) |
| + Leiter-Suche über alle Märkte | stündlich |
| Tagesbericht | 07:13 UTC |

Ein Alert kommt nur, wenn **netto ≥ 1 %**, **≥ $10 Gewinn** und **≥ 6 % p.a.** erreicht sind. Dieselbe Gelegenheit wird höchstens alle 12 h erneut gemeldet, außer sie verbessert sich um ≥ 0,5 Prozentpunkte. Alle Schwellen stehen in `arb_config.json`.

## Lokal

```bash
pip install -r requirements.txt
python arb_scanner.py --dry-run --no-discover   # nur ausgeben
python -m pytest tests/ -q                      # Offline-Tests mit Preisen vom 30.11.2026
```

Weitere Paare: neuen Eintrag unter `pairs` mit `relation` (`kalshi_implies_poly`, `poly_implies_kalshi` oder `equivalent`). **Vorher die Regeln beider Märkte lesen**, denn die Relation ist die eigentliche Annahme.
