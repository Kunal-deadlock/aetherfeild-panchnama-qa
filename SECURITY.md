# Security and privacy

AetherField is a local research prototype. It is not approved for real claim
data or production use.

## Reporting a vulnerability

Open a private security report through the repository host, or contact the
maintainers directly if a private channel is listed on the repository profile.
Do not include real claim data, coordinates of real plots, or credentials in a
report.

## Design rules

- The server binds to `127.0.0.1` only. Do not expose it to a network.
- Credentials come from environment variables or a local `.env` file. Never
  commit `.env`, tokens, or keys. `.env.example` shows required names only.
- The scoring API never returns geometry. Geometry is treated as identifying
  farm data and is read only from the local synthetic claims file by the
  dashboard.
- `/local-data/` uses an explicit allowlist: only `SYNTHETIC_claims.geojson`
  and `SYNTHETIC_claims.csv` are served. Other paths are rejected.
- Validation errors return field locations only and do not echo request
  bodies. Unhandled errors return a generic message and log only the exception
  class.
- Local exports are for local use only. Keep them on your machine.
- Do not add real personal data, photographs, or claim documents to the repo.

## Dependencies

Dependencies are pinned in `requirements.txt`. Run `python -m pip_audit -r
requirements.txt` when updating pins. Report known issues through the private
channel above.
