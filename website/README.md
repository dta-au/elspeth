# ELSPETH public website

Five static HTML pages; no generator, dependency install or compilation step.
The published routes remain `index.html`, `authoring.html`, `assurance.html`,
`use-cases.html` and `get-started.html`. Serve `website/` with a static server:

```bash
python3 -m http.server 8080 --bind 127.0.0.1 --directory website
node website/check-contrast.mjs
```

The Pages workflow uploads this directory directly on relevant website/workflow
pushes to the protected repository default branch. Manual dispatch from that
same branch is also supported. Pull requests and untrusted refs cannot deploy.
Deployment uses a GitHub-hosted runner and the existing `github-pages` environment.
A local preview leaves the deployed site unchanged.
The workflow publishes the entire `website/` folder, including this README and
`tutorial-site/`. Only put public material here.

## Content and visual sources

The site explains authoring, evidence review, use-case assessment and local
setup. Capability and readiness claims follow the repository README,
`docs/release/guarantees.md`, Composer guide, configuration reference and
operating runbooks. Illustrative scenarios are not deployed-service claims.
Release and database-upgrade paragraphs remain under release-coordinator
custody; reconcile them with the target release before publishing.

`tokens/colors.css` mirrors the Composer's semantic colour roles from
`src/elspeth/web/frontend/src/styles/tokens.css`: navy navigation, teal
workspace and warm paper surfaces. Website badge text retains its existing
4.5:1 text variants; the application's badge palette has a different non-text
contrast requirement. `site.css` supplies the reading layout. Fonts (Inter and
JetBrains Mono, SIL OFL-1.1) and Lucide are served locally; this site contains no
analytics or third-party asset requests. Outbound documentation links leave
the site when followed.

Navigation uses native `details` on narrow screens and works without JS.
`site.js` adds theme persistence, Escape/outside-click menu dismissal and
clipboard controls with a live status message. Theme and clipboard controls
are progressive enhancements.

## Verification

Run the existing website contract tests serially, using the intended source
roots in a worktree. Check internal assets and repository-document links,
including fragment identifiers. Inspect all five pages at desktop and narrow
widths in both themes; exercise keyboard navigation, theme persistence and
clipboard success/failure. Include a no-JavaScript check and a 320 CSS-pixel
reflow check. Automated accessibility checks supplement visual/keyboard review;
they do not establish complete accessibility conformance.

`check-contrast.mjs` checks the 44 opaque foreground/background combinations
used for body, secondary and muted text, links, and primary buttons in the two
themes. It includes known contrast and parser controls. Actual page composition
and interactive states still need browser checks.

## Composer screenshots

The workspace, gate inspector and run results show one local Composer session
captured on 3 December 2026 from the checkout at
`295676d73f82bcbd11e6be2ba0874e28b5189ce7`. Its inputs are the shipped
[threshold-gate settings and sample CSV](../examples/threshold_gate/).

Use a fresh local session with the User role to recreate the views.

1. Under **Detail level**, select **Show technical detail** to reveal
   **Import YAML**. Upload the sample `input.csv` and bind it to the `primary`
   source when importing the example YAML. Change the sink paths to
   `outputs/<session-id>/normal.csv`, `outputs/<session-id>/high_values.csv`,
   and `outputs/<session-id>/gate_errors.csv`
   using the session ID from the browser URL. Omit the CLI example's
   `landscape` section because the web service owns its audit store.
2. Open **Workflow** with the conversation pane visible and all five nodes in
   view. Select **amount_threshold**, then expand **Connections & schema** to
   see the condition, both routes and the gate error sink.
3. Close the inspector, choose **Run pipeline**, confirm the listed inputs and
   outputs, then open **Run**. The capture shows eight source rows, eight
   successful tokens, complete audit closure and both CSV files.

The API and frontend ran on loopback with isolated SQLite state. The capture
used the authenticated upload and YAML import APIs, without a provider call.
Chromium captured each 1440 × 960 view at device scale 1. The website images
start at the Composer toolbar. Cropping the 44-pixel service notice from the
top of each capture produces a 1440 × 916 lossless WebP.
