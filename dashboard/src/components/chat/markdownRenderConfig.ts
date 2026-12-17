import "./chatMarkdown.css";

export const MARKDOWN_RENDER_MAX_LIVE_NODES = 320;

// The chat text size setting owns code block sizing, so the library's per-block
// size menu would be inert under the global override.
export const CHAT_CODE_BLOCK_PROPS = {
  showFontSizeButtons: false,
};

// Heading sizes are relative to the markdown body so the chat text size
// setting scales the whole hierarchy together. At the 14px default these
// resolve to 22 / 18 / 16 / 15 / 15 / 15px.
export const CHAT_MARKDOWN_HEADING_STYLE = {
  "--ms-text-h1": "1.5714em",
  "--ms-text-h2": "1.2857em",
  "--ms-text-h3": "1.1429em",
  "--ms-text-h4": "1.0714em",
  "--ms-text-h5": "1.0714em",
  "--ms-text-h6": "1.0714em",
  "--ms-flow-heading-1-mt": "0",
  "--ms-flow-heading-1-mb": "0.5em",
  "--ms-flow-heading-2-mt": "1em",
  "--ms-flow-heading-2-mb": "0.4em",
  "--ms-flow-heading-3-mt": "0.8em",
  "--ms-flow-heading-3-mb": "0.3em",
  "--ms-flow-heading-4-mt": "0.6em",
  "--ms-flow-heading-4-mb": "0.2em",
  "--ms-flow-heading-5-mt": "0.4em",
  "--ms-flow-heading-5-mb": "0.15em",
  "--ms-flow-heading-6-mt": "0.4em",
  "--ms-flow-heading-6-mb": "0.15em",
};
