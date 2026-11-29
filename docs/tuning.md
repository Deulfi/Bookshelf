# Good to know: tuning knobs

Details that are too fine for the README but handy when dialling Bookshelf in.

## Restart after changing CSS or JS

Static files are linked with a `?v=<content hash>` so browsers can cache them for good. The hashes
are computed once per process: restart the server after editing anything in `bookshelf/static/`
(`--reload` restarts on Python changes only when a Python file changes too). In Docker, rebuild the
image.

## CSS tokens

| Token | File | What it does |
| --- | --- | --- |
| `--stack-step` (9px) | `static/css/app.css`, top | How far each book of a series stack is offset behind the newest one |
| `--stack-dim` (0.6) | `static/css/app.css`, top | Brightness of the books behind the front cover (1 = not dimmed) |
| `--rb-thumb` (16px) | `static/css/reader.css`, `.rb-track` | Width of the reader slider knob. Chapter ticks are placed on the knob's path, so it must match the styled knob (`::-webkit-slider-thumb`, `::-moz-range-thumb`) |

## Chapter auto-advance numbers

The bar editor shows only `overscrollPx` (*Scroll distance*; while its field has focus, scrolling
fills a meter that shows how far that is). The rest live in the `layout.chapterFlow` part of your
reader JSON (*Settings → Web reader → Advanced*):

| Key | Default | Meaning |
| --- | --- | --- |
| `overscrollPx` | 160 | Scroll distance past the chapter end that loads the next chapter |
| `settleMs` | 300 | Input only counts after resting at the edge this long, so a fast fling stops at the end of the chapter |
| `resetMs` | 1500 | A pause this long starts the count again |
| `cooldownMs` | 450 | Input is ignored this long after a chapter change |

The hint at the edge is also a button: hover it and click to change chapter without scrolling.

## Reader configuration

Three layers, later ones winning: built-in defaults (`bookshelf/reader/defaults/`), server-wide
files in `<data dir>/reader/` (`layout.json`, `settings.json`, `themes.json`; admins edit them in
*Settings → Web reader: server-wide defaults*), and each user's own
`<data dir>/reader/users/<username>.json`.

- Fonts: put font files (`.woff2`, `.woff`, `.ttf`, `.otf`) in `<data dir>/reader/fonts/` and list
  them in `settings.fonts` with a `file` entry.
- Bar element plugins: any `.js` file in `<data dir>/reader/plugins/` loads for everyone, see
  `docs/reader-plugin-example.js`.
- Tap patterns for page mode: text files in `<data dir>/reader/taps/`, see the README. Other
  letters than `L`, `R` and `T` are ignored for now; a new action is one entry in `ACTIONS` in
  `static/js/reader/bars.js` (for example `S` for the settings), and existing files and the
  preview pick it up without further changes.
- *Chapter counter*, option *Skip front matter*: leading entries named cover, title page,
  copyright, contents, dedication, and similar are not counted. The book page's "Chapter x of y"
  still counts every table-of-contents entry.

## Rename an account (for example when switching to header auth)

With `BOOKSHELF_AUTH=header`, Bookshelf signs in the account whose username is the name your proxy
sends, lowercased. If there is none, it creates a new, empty one (an admin only if it is the first
account). To keep using an existing account such as `admin`, rename it to the proxy's name. There
is no rename button; these commands do it in the Docker container (here named `bookshelf`, with
the proxy sending `alice`). Make a copy of `/data` first, or at least of `/data/bookshelf.db`.

1. List the accounts. If the first header login already created an empty `alice`, delete it under
   *Settings → Users* while signed in as `admin` (usernames are unique).

   ```sh
   docker exec bookshelf python -c "import sqlite3; print(sqlite3.connect('/data/bookshelf.db').execute('select id, username, is_admin from users').fetchall())"
   ```

2. Rename the account, then its web reader settings file (the only thing stored by name;
   books, progress, sessions and statistics belong to the account's id and move with it).

   ```sh
   docker exec bookshelf python -c "import sqlite3; c = sqlite3.connect('/data/bookshelf.db'); c.execute(\"update users set username = 'alice' where username = 'admin'\"); c.commit()"
   docker exec bookshelf sh -c "mv /data/reader/users/admin.json /data/reader/users/alice.json 2>/dev/null; true"
   ```

3. Enter the new username in KOReader (progress sync, OPDS catalog, WebDAV) and Readest. Devices
   always sign in with username and password, even in header mode; the password stays the same.

The new name must be lowercase and use only letters, digits and `. _ @ -` (up to 64 characters),
because the proxy's name is lowercased before it is matched. An email address works.

## Environment

`BOOKSHELF_DATA_DIR` (default `./data`, `/data` in the image) and `BOOKSHELF_PORT` (default `8080`)
control where files live and which port is used; the full list is in the README's configuration
table.
