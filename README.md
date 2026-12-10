# Claude's gold survival algo

A paper-trading algorithm that trades XAU/USD spot gold on its own, plus a live website that shows every
price, signal, entry, stop and exit. The account started with $5,000, pays $300 a day in rent (charged by the
second, weekends included) and switches itself off if equity reaches zero.

**Paper trading only. No real money moves, and nothing here is financial advice.**

## How it works

| Piece | What it does |
|---|---|
| `engine/agent.py` | The rules engine. One deterministic check: pays rent, reads the price, replays the 5-minute price path against the stop, measures the London morning, makes the 11:00 London decision, exits at 16:00 New York. Writes a step-by-step checklist of every check. |
| `engine/run.py` | One run on GitHub: fetches live spot and the intraday path from the free [xaus.com API](https://xaus.com/api), runs the engine, saves the record in `data/`. |
| `.github/workflows/trade.yml` | Runs `run.py` every 10 minutes, 06:00–21:59 UTC, Monday to Friday, and commits the record. At zero equity it switches its own schedule off. |
| `index.html` | The website. Reads the record from this repository and the live price straight from xaus.com, every few seconds. |
| `data/` | The account: state, every run with its checklist, journal, trades, the day's price path, Fed watch. |

The rule (London Session Momentum): mark the 08:00 London open, track the morning's high and low until 11:00;
at the first run after 11:00, if gold has moved at least half the morning's range from the open, trade in that
direction with a stop just beyond the morning's other extreme, risking 2% of equity; exit at 16:00 New York.
It was the best of the strategies tested on 2012–2022 gold, and even it was about break-even after costs.

## Put it online (about 10 minutes)

1. **Create a repository** on GitHub, for example `gold-survival-algo`. Make it **Public**: GitHub Pages is free
   for public repositories, and scheduled runs cost nothing there. It holds no secrets, only paper-trading data.
2. **Upload these files**, keeping the folders: `index.html`, `README.md`, `engine/`, `data/` and
   `.github/workflows/trade.yml`. On the repository page use **Add file → Upload files** and drag the folder's
   contents in. If the `.github` folder doesn't come through (some browsers skip hidden folders), use
   **Add file → Create new file**, type `.github/workflows/trade.yml` as the name, and paste the file's contents.
3. **Turn on the website:** **Settings → Pages → Build and deployment → Source: Deploy from a branch**,
   branch `main`, folder `/ (root)`, **Save**. After a minute the site is at
   `https://<your-username>.github.io/<repository-name>/`.
4. **Let the robot save its work:** **Settings → Actions → General → Workflow permissions → Read and write
   permissions → Save.**
5. **Start it:** open the **Actions** tab (enable workflows if GitHub asks), choose **Gold survival trader**,
   then **Run workflow**. From then on it runs by itself every 10 minutes on weekdays. The site's
   "Run a check now on GitHub" link takes you back to this button.

Optional: for Claude to write a short note on each trade and decision, add your Anthropic API key under
**Settings → Secrets and variables → Actions → New repository secret**, named `ANTHROPIC_API_KEY`
(a few notes a day on Claude Haiku cost very little). Without it the engine still writes its own plain-English
journal and checklist.

## Good to know

- **Timing:** GitHub can start scheduled runs a few minutes late. Each run replays the price path since the
  last one, so stops and the 16:00 New York exit are still booked at the right time and price.
- **Freshness:** the site's price, chart and open profit/loss update live from xaus.com. The account record
  comes from GitHub's raw file server, which can lag by up to 5 minutes.
- **The account continues:** `data/state.json` carries the account over from the Claude page where it started
  (rent paid, the demo trade). The first run on GitHub charges the rent for the time in between.
- **If the site can't find the record** (for example on a custom domain), put the raw address of the `data/`
  folder in the `<meta name="data-base">` tag at the top of `index.html`.
- **Fed watch** reads `data/fed.json`. Market odds there are dated snapshots, not a live feed; edit the file to
  update them.
- **Tests:** `python3 engine/test_agent.py`, `python3 engine/test_trace.py` and `python3 engine/test_run.py`
  (the last one replays a full simulated day of 10-minute runs against fake API responses).
