# Third-party notices

Azella's MIT license applies to its own code and bundled sample assets. Source releases contain dependency declarations. Packages installed from those declarations and container base images retain their respective licenses.

The Python distributions used by the bots include the following direct dependencies. Consult the license files in the installed distributions for legal terms and notices.

| Packages | License |
| --- | --- |
| aiogram, aiosqlite, argon2-cffi, discord.py, openpyxl | MIT |
| aiohttp | Apache-2.0 AND MIT |
| httpx, pypdf, python-dotenv | BSD-3-Clause |
| Pillow | MIT-CMU |
| google-genai, tzdata | Apache-2.0 |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| defusedxml | PSF |
| psycopg, psycopg-binary | LGPL-3.0-only |

Transitive packages retain their own license terms. These include certifi under MPL-2.0. Studio's PostgreSQL client and the libraries packaged inside its wheel retain their upstream licenses. The Compose Ollama profile references the upstream image. Model files are chosen and downloaded by the operator, and each model has its own license.

See [catalog rights](CATALOG-RIGHTS.md) for bundled example data and artwork.
