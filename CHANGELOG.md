# CHANGELOG

<!-- version list -->

## v1.3.0 (2026-10-10)

### Bug Fixes

- **main**: Werkzeugfilter nachladen und Heartbeat den Prozess beenden lassen

### Features

- **hermes**: Hermes Agent als Backend statt eigenem Claude-Agenten

- **progress**: Hermes' Werkzeugsuche als eigene Zeile anzeigen


## v1.2.1 (2026-07-29)

### Documentation

- Kostenmodell und die zwei nicht offensichtlichen Hebel festhalten

### Performance Improvements

- **agent**: Kosten pro Frage von ~10 auf ~3,6 Cent senken


## v1.2.0 (2026-07-29)

### Bug Fixes

- **vault**: Fehlgeschlagenen Pull nicht als Erfolg melden

### Chores

- Totes enabled aus VaultLike entfernen, uv.lock-Version heilen

### Features

- **agent**: Sessions pro Topic statt pro Chat fuehren


## v1.1.0 (2026-07-28)

### Bug Fixes

- **bot**: Tipp-Indikator ins Topic der Frage schicken, nicht nach General

### Documentation

- **plan**: Implementierungsplan fuer die Fortschrittsanzeige

- **plan**: Karenzzeit-Test braucht echte await-Punkte

- **spec**: Fortschrittsanzeige im Telegram-Chat entwerfen

### Features

- **agent**: Werkzeugschritte des Laufs als Fortschritt melden

- **bot**: Fortschritt waehrend des Laufs als stumme Statusnachricht zeigen

- **progress**: Fortschrittsanzeige fuer laufende Agent-Laeufe

- **vault**: Pull() liefert bool und has_changes() ergaenzen


## v1.0.2 (2026-07-27)

### Performance Improvements

- **docker**: Venv-Layer von Code-Aenderungen entkoppeln, uv pinnen


## v1.0.1 (2026-07-27)

### Bug Fixes

- **vault**: Ersten Pull nicht von der Cooldown-Bremse verschlucken


## v1.0.0 (2026-07-27)

### Bug Fixes

- **main**: Heartbeat-Task selbst besitzen und beim Shutdown canceln

- **vault**: Abschluss-Push nur bei einsatzbereitem Vault

### Features

- Erste stabile Version, Schnittstellenzusage dokumentiert

### Breaking Changes

- Ab 1.0.0 gelten Env-Variablen, Commands, VAULT_PATH und der Healthcheck-Vertrag als stabil und
  aendern sich nur noch mit einem weiteren Major-Release.


## v0.1.0 (2026-07-27)

- Initial Release
