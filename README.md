# Welease Bike Platform

FastAPI-backend + beheerportaal (`admin.html`) voor fietsen, aanvragen en handelaars.

## Rollen

- **Admin**: ziet en beheert alles (fietsen, shops, handelaars, accounts, alle aanvragen).
- **Handelaar** (bv. Bike Republic, Velektro): ziet alleen de eigen fietsen, kan die toevoegen/aanpassen/verwijderen en prijzen wijzigen, en krijgt de aanvragen voor de eigen fietsen in een eigen dashboard.

Elke fiets onthoudt welke handelaar hem aanbiedt (`bikes.dealer_id`). Een nieuwe aanvraag wordt automatisch aan die handelaar gekoppeld (`submissions.dealer_id`), via `bike_id` of anders merk + model.

## Omgevingsvariabelen (Railway)

| Variabele | Verplicht | Uitleg |
|---|---|---|
| `SECRET_KEY` | ja | Lange willekeurige string, ondertekent de sessies. Bv. `python -c "import secrets;print(secrets.token_hex(32))"` |
| `ADMIN_PASSWORD` | aanbevolen | Startwachtwoord voor het admin-account (enkel gebruikt bij de eerste start). Zonder deze variabele wordt een tijdelijk wachtwoord in de logs gezet. |
| `ADMIN_USERNAME` | nee | Standaard `admin` |
| `DATABASE_URL` | ja (prod) | PostgreSQL, zet Railway automatisch |
| `RESEND_API_KEY`, `EMAIL_FROM`, `NOTIFY_EMAIL` | voor mails | Zoals voorheen |
| `PORTAL_URL` | nee | Link in de mails naar het portaal |
| `ALLOWED_ORIGINS` | nee | Kommagescheiden domeinen van de klantensites (standaard `*`) |
| `COOKIE_SECURE` | nee | `1` (standaard). Zet op `0` voor lokaal testen zonder https |

`ADMIN_KEY` wordt niet meer gebruikt om in te loggen. Als die nog op een eigen waarde staat (niet `velektro2024`), wordt ze eenmalig het startwachtwoord van de admin.

## Lokaal draaien

```bash
pip install -r requirements.txt
SECRET_KEY=dev ADMIN_PASSWORD=dev-wachtwoord COOKIE_SECURE=0 uvicorn app:app --reload
```
