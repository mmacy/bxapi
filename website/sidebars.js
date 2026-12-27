// @ts-check

/** @type {import('@docusaurus/plugin-content-docs').SidebarsConfig} */
const sidebars = {
  // The hand-written pages, in the order the README lists them.
  guides: [
    { type: "doc", id: "README", label: "Get started" },
    "docs/play-a-game",
    "docs/play-a-campaign",
    "docs/client-guide",
    "docs/configuration",
    { type: "doc", id: "examples/README", label: "Example client" },
    { type: "doc", id: "LICENSE-OGL", label: "Open Game License" },
  ],
  // List the reference pages in the workflow order from bxapi.openapi_schema.TAGS.
  reference: [
    "reference/index",
    "reference/endpoint/meta",
    "reference/endpoint/rules",
    "reference/endpoint/dice",
    "reference/endpoint/generate",
    "reference/endpoint/characters",
    "reference/endpoint/adventures",
    "reference/endpoint/settings",
    "reference/endpoint/sessions",
    "reference/endpoint/saves",
    "reference/endpoint/campaigns",
  ],
};

export default sidebars;
