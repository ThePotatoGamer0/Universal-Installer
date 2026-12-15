# Universal-Installer landing page

`site/` holds the static download page (`index.html`) and the apps page
(`apps.html`). Both are plain HTML with no build step and no dependencies.

`apps.html` fetches `apps.json` from the repo at runtime, hides entries marked
`hidden`, and renders each app's `name`, `description` and `tags`. To control
what shows up there, edit `apps.json`; the page needs no changes. Apps without a
`description` still appear, just without a summary line.

## Deploy on Vercel

1. Install the CLI once: `npm i -g vercel`
2. From this `site/` folder run: `vercel`
3. For production: `vercel --prod`

When prompted for a framework, choose **Other**. Vercel serves `index.html`
statically and applies the security headers in `vercel.json`.

Alternatively, import the repo in the Vercel dashboard and set the project
**Root Directory** to `site`.

## How the download works

The download button fetches
`https://raw.githubusercontent.com/ThePotatoGamer0/Universal-Installer/main/Install-Universal-Installer.bat`
into a Blob and saves it as `Install-Universal-Installer.bat`. This is needed
because browsers ignore the `download` attribute on cross-origin links and show
GitHub's raw text view instead. The page stays fully static and needs no
backend. Keep that URL in the small script at the bottom of `index.html` in sync
with the repo and branch.
