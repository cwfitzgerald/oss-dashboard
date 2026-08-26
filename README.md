# OSS Dashboard

Open source I built for myself to help manage all of my tasks. Also provides repository insights to track PRs that are "falling through the cracks".

The insights page and the dashboard can be used independently.

## Running

Requires [`uv`](https://docs.astral.sh/uv/getting-started/installation/) installed. Then `uv run oss-dashboard`.

OSS Dashboard needs a github token. It will pull from `GH_TOKEN`, then `GITHUB_TOKEN`, then will get a token from the `gh` command line tool.

## Insights

Pulling all the information for a large repository can take a few hours due to github rate limits running out quickly. To prime with wgpu's information as of 2026-08-26, [grab it here](https://cdn.cwfitz.com/static/gfx-rs_wgpu_20260826.insights) and then click "import" and select the insights file. From there repository refreshes will be incremental.

To pull an arbitrary repository, type the github slug into the dropdown and hit enter. Then you will be allowed to refresh the repo, which will pull the data, newest first. If your github rate limit hits 1000 (configurable in settings), it will pause import.  Partial refreshes do provide meaningful data, but subsequent refreshes will continue backfilling.

![insight page](etc/insights.png)
