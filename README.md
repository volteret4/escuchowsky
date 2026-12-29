# Escuchowsky

Tres webs para descubrir música a partir de lo que escuchas en Last.fm:

**[Instalación](#instalación-individual)** · **[Uso](#uso)** · [Documentación](https://volteret4.github.io/docs/proyectos/escuchowsky/)

- **Escuchowsky**: compara las escuchas de varios usuarios por género.
- **Musthear**: explora colecciones de discos imprescindibles y te enseña los que aún no has escuchado.
- **Tumtumpa Discover**: propone música nueva a partir de tus escuchas.

## Para qué sirve

Para responder «¿qué me estoy perdiendo?» con datos: lo que escuchan otros y tú no, o lo imprescindible de cada género que aún no conoces.

[Versión pública de Musthear](https://volteret4.github.io/must_hear/), solo para explorar las colecciones.

## Instalación individual

Necesitas Docker y una clave de la API de Last.fm. Escuchowsky y Musthear necesitan además la base `db/must_hear.db`, que no se distribuye con este repo; sin ella no tienen datos.

```bash
git clone https://github.com/volteret4/escuchowsky.git
```

Cada web tiene su imagen. Por ejemplo, Musthear:

```bash
cd escuchowsky && docker build -f Dockerfile.musthear -t musthear .
```

```bash
docker run -d --name musthear --restart unless-stopped -e DB_PATH=/app/db/must_hear.db -v "$PWD/db:/app/db" -p 8752:5002 musthear
```

Last.fm solo deja usar su API con cuenta Pro desde diciembre de 2026. Las webs usan
`lastfm_compat.py` dentro del propio proceso: responde con el JSON de Last.fm pero con datos de
ListenBrainz (el usuario se busca allí con el mismo nombre), MusicBrainz, Cover Art Archive y
Wikipedia, sin clave. `LASTFM_API_URL` (y `LASTFM_API_KEY`) apuntan a otro servidor con esa API.

Se abre en <http://localhost:8752>. Las otras dos se construyen con `Dockerfile.escuchowsky` y `Dockerfile.tumtumpa`, y escuchan en el puerto 5001. Tumtumpa Discover no usa la base, y admite `YOUTUBE_API_KEY`.

El `docker-compose.yml` de este repo es el despliegue en producción, con proxy y WAF: no hace falta para probarlo.

## Uso

**Versión pública de Musthear:** <https://volteret4.github.io/must_hear/>.

- **Musthear** (puerto 8752): elige una colección y escribe tu usuario para ver qué discos te faltan por escuchar.
- **Escuchowsky** (8751 con tumtumpa): compara las escuchas de varios usuarios por género.
- **Tumtumpa Discover** (8753 con tumtumpa): escribe tu usuario y te propone música nueva.

## Instalación desde tumtumpa

Este módulo forma parte de [tumtumpa](https://volteret4.github.io/tumtumpa-web/), que permite elegir qué módulos instalar: [ver la instalación](https://github.com/volteret4/tumtumpa-web#instalación). Allí se llama `escuchowsky`.
