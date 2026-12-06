# Options Signal Generator: auto-updating dashboard

A GitHub Actions job runs `run_signals.py` every weekday during market hours. It downloads prices and option chains with yfinance, runs the trend + volatility model and the walk-forward backtest, and commits the results to `docs/data/`. GitHub Pages serves `docs/` as a website that reads those files.

**Research tool, not financial advice.** The backtest prices options synthetically (yfinance has no option history). See the About tab on the site for all the limitations.

## One-time setup (about 10 minutes)

1. **Create a repo.** On github.com click **+ → New repository**. Name it (e.g. `options-signals`) and make it **Public**. GitHub Pages is free only for public repos, which means anyone with the link can see the site. Don't tick "Add a README".
2. **Upload the files.** On the new repo's page click **uploading an existing file**. Drag in **everything inside** this folder, *including* the hidden `.github` folder. Then click **Commit changes**.
   - If your file browser hides `.github`: on Mac press `Cmd+Shift+.`; on Windows, View → Show → Hidden items. Or create the workflow by hand: **Add file → Create new file**, name it `.github/workflows/update.yml`, and paste in the contents of that file.
3. **Allow the workflow to save data:** **Settings → Actions → General → Workflow permissions → Read and write permissions → Save.**
4. **Turn on the website:** **Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main`, folder: `/docs` → Save.** About a minute later the site is live at `https://<your-username>.github.io/<repo-name>/`.
5. **Run it once now:** **Actions** tab → if asked, click "I understand my workflows, go ahead and enable them" → **Update signals** → **Run workflow**. It takes about 3–6 minutes. Once it's done and Pages redeploys (another minute), the demo data is replaced by real data.

After that it runs on its own every weekday at about 1:45 PM Mountain time (12:45 PM in summer).

## Changing settings
Edit `config.yaml` on GitHub (pencil icon) and commit. The next run uses the new values. To get them right away, use **Actions → Update signals → Run workflow**.

## If something breaks
- **Actions tab shows a red ✕:** click the run to see the log. The most common cause is Yahoo rate-limiting GitHub's servers. The site keeps showing the last good data, with a "stale" warning. Re-run later.
- **Site shows "DEMO DATA":** the workflow hasn't completed successfully yet.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The daily data commits normally count as activity, but if runs stop, re-enable them on the Actions tab.

## Files
| Path | What it is |
|---|---|
| `run_signals.py` | The engine (same logic as the Colab notebook) |
| `config.yaml` | All settings |
| `.github/workflows/update.yml` | The schedule |
| `docs/index.html`, `docs/app.js`, `docs/style.css` | The website |
| `docs/data/latest.json` | Latest results (written by the engine) |
| `docs/data/history.json` | Rolling log of past daily signals |
