# Quenched early

A self-updating, date-wise archive of papers on massive quiescent and quenched galaxies at z > 3 in the JWST era, from observations to theoretical explanations, with a phone alert for every new paper.

Every morning at 08:17 India time, GitHub runs `fetch_papers.py`, which:

1. searches arXiv (astro-ph.GA and astro-ph.CO) for papers on quiescent, quenched or post-starburst galaxies,
2. keeps the ones about z ≳ 3 (an explicit redshift ≥ 3, "early Universe", "N Myr after the Big Bang", or "high redshift" together with JWST or "massive"),
3. labels each one **Observation**, **Theory & simulation** or **Both**, and adds topic tags (AGN & black holes, number densities & ΛCDM, and so on),
4. saves everything to `papers.json` and publishes the website (`index.html`) on GitHub Pages,
5. sends a notification to your phone through [ntfy](https://ntfy.sh) for each new paper, with links to the abstract, the PDF and the tracker.

The first run fills in everything since July 2022 without sending alerts. After that, you get one alert per new paper, or a single summary if more than six arrive on the same day.

## Setup (about 5 minutes)

1. **Put these files in a new GitHub repository**, for example `jwst-quiescent-tracker`. It must be public for free GitHub Pages.
2. **Turn on the website:** in the repository, go to *Settings → Pages*, and under *Build and deployment* set *Source* to **GitHub Actions**.
3. **Choose a private alert channel:** go to *Settings → Secrets and variables → Actions → New repository secret*. Name it `NTFY_TOPIC` and give it a hard-to-guess value (a random string works well, since anyone who knows the name can read the alerts).
4. **Subscribe on your phone:** install the **ntfy** app (Android or iPhone), tap **+**, and subscribe to the same name.
5. **Run it once:** go to *Actions → Update tracker → Run workflow*, tick **Send a test notification to my phone**, and press **Run workflow**. In a few minutes you'll get the test alert and a "tracker is live" alert, and the site will be at `https://<your-username>.github.io/jwst-quiescent-tracker/`.

From then on it runs by itself every day.

## State of the field summary

The **State of the field** button at the top of the site opens a review of where the research stands: the current observational picture, the models proposed and what each explains or struggles with, which findings are now explained and how, the open questions, and how the picture has shifted over the past year. Every point links to the papers it rests on.

`summarize_field.py` writes it by sending all the abstracts to Claude (Claude Opus 5.5) and saving the answer to `summary.json`. A static site can't call Claude when you click, because that would expose the API key, so the summary is prepared in advance by the workflow. It is rewritten once a week if new papers have arrived, or straight away if you run the workflow with **Rewrite the State of the field summary now** ticked.

To turn it on, add a repository secret named `ANTHROPIC_API_KEY` (create a key at console.anthropic.com). Each rewrite reads roughly 150-180k tokens of abstracts and costs about $1, so weekly updates come to a few dollars a month. Without the secret, the button explains that no summary has been written yet. The summary is generated from abstracts only, so check the cited papers before relying on a claim.

## Adjusting it

- **A paper was missed, or one doesn't belong:** add its arXiv ID to `include` or `exclude` in `overrides.json`.
- **A label is wrong:** add `"2501.01234": "theory"` (or `observation` / `both`) under `type` in `overrides.json`.
- **Search more broadly or narrowly:** edit the settings at the top of `fetch_papers.py`. `START_DATE` sets how far back it goes (use `2017-01-01` to include the ground-based z ~ 3–4 detections), `CATEGORIES` sets the arXiv lists, and `API_TERMS` sets the words searched for.
- **Rebuild the archive after changing the filter:** run the workflow with **Re-scan everything since the start date** ticked.

Every Sunday it also re-checks all tracked papers, so journal references and DOIs appear once papers are published.

## Notes

- The observation/theory labels and the plotted redshift are worked out from the title and abstract, so a few will be off. `overrides.json` fixes labels.
- If arXiv is down, the run fails and GitHub emails you. The next run catches up, because each daily run re-scans the last 21 days.
- GitHub pauses scheduled jobs in repositories with no activity for 60 days. The workflow makes a small commit when needed so that doesn't happen.
