# Maintain the documentation site

Use Node.js 22 or newer and [uv](https://docs.astral.sh/uv/). Run these commands in `website/` and open <http://localhost:3000/bxapi/>.

```sh
npm ci
npm run build
npm run serve
```

## Edit a guide

Edit the tracked source in the repository root, `docs/`, or `examples/`. The build replaces the files in `generated/`. Use relative links to source files so links work on GitHub and the site. Add new guides to [the guide list](../README.md#guides) and [the sidebar](sidebars.js). The build fails on broken links and anchors.

Run `npm start` for live preview. After each guide edit, run `node scripts/stage-pages.mjs` in another terminal. The script copies the guides into `generated/content/` and skips [the API contract](../docs/spec.md).

## Edit the API reference

Edit route summaries, docstrings, models, error descriptions, and examples in `src/bxapi/`. For conventions that apply across routes, edit [openapi_schema.py](../src/bxapi/openapi_schema.py). Write operation references as a method and path in backticks, such as `POST /v1/sessions`. The build links each mention and fails if the operation doesn't exist.

Run `npm run build` to regenerate the reference and check the site. To diagnose a change, compare the server export from `uv run python -m bxapi.openapi` with the output of each stage.

1. [prepare-openapi.mjs](scripts/prepare-openapi.mjs) adapts the export for Docs MD in `generated/openapi.json`. It also builds `generated/curl-samples.json` from the first successful exchange for each operation.
2. [Docs MD](https://github.com/speakeasy-api/docs-md) uses [speakeasy.config.mjs](speakeasy.config.mjs) to generate pages in `generated/content/reference/` and schemas in `generated/embeds/`.
3. [fix-embeds.mjs](scripts/fix-embeds.mjs) corrects escaped braces and links operations in the embeds. Docusaurus runs the [remark plugins](src/remark/) when it renders the pages.

## Upgrade Docs MD

Keep an exact version in [package.json](package.json). The scripts and plugins explain the workarounds for 0.2.37. Remove each one the new release no longer needs. Check the rendered pages after the upgrade.

- Compare the save import example with the recorded JSON. The 128-bit random number generator values must survive without rounding.
- Check operations with more than four parameters, fixed query values, tagged unions, and tuples of arrays. Check that responses sharing a schema show their respective examples.
- Check response headers, empty 204 and 304 responses, and error tabs. The About page describes the fields of `Problem` once.
- Check example captions and curl commands against the recorded exchanges. Verify that long rows of response tabs wrap before the table of contents.
