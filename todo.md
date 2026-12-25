# Not done

README's "Known limits" says what this cannot do today. This file says what is
meant to move and what each item is blocked on. Nothing here is scheduled.

## Still missing since going public (2026-11-09)

**A Chrome Web Store listing.** Releases carry the extension as a zip
(`scripts/release.sh`). The store gives one-click install but reviews every
change, and the publisher account showed "2 published, limit 2" on 2026-11-02;
check that limit first.

## Known gaps, no plan

- **Chromium browsers other than Google Chrome.** `OBU_CHROME_APP` exists;
  none has been tried.
- **Tabs a page opens with `window.open()` or a POST form** open in front and
  are not grouped, so `close_session()` does not see them. Links and GET forms
  the agent clicks are handled (docs/design.md); `window.open()` returns a
  window its caller may use, which a background tab opened for it could not
  be, and `Page.navigate` cannot carry a POST body.
- **Extensions that talk to a desktop app** (1Password, Codex) reach it through
  a native messaging host, whose manifest apps register only in the everyday
  Chrome's folder; in the agent Chrome they cannot connect until the manifest
  is linked into its `NativeMessagingHosts/`. The author's setup does that by
  hand; it is a general problem and may belong in `install.sh`.
- **Sub-agents** inherit their parent's session id and share its tabs. Telling
  them apart needs an id the agent host does not export.
