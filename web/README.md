# The web app

The pages people use, as a Next.js static export served by nginx in the `audit-web` container. It has no server code:
every page reads the audit API as JSON, on the same address (nginx passes `/audit`, `/mcp`, `/docs` and `/reports` on).

```bash
npm ci
npm run dev                 # against a running API: AUDIT_API_URL, default http://127.0.0.1:8765
npm run lint && npm run typecheck && npm test
npm run build && npm run e2e   # browser tests over fixtures/, no API running
node scripts/shot.mjs /tmp '/ui/runs' '/ui/runs@390x800' '/ui/runs#dark'   # screenshots over the fixtures
```

## Adding or moving a page

1. **Route.** The JSON it reads is a route tagged `ui` (a read route goes in `auditor/routes/<area>.py`) with a model in
   `auditor/api_models/<area>.py`. Lists take `limit` and `offset` and return `total`. Run
   `python scripts/ui_contract.py`, then `npm run api:types`. `useApi`, `get` and `send` accept only those routes.
2. **Page.** `src/app/ui/<area>/page.tsx` holds only the title and the component beside it. Add the address to `STATIC`
   in `routes.mjs`, or to `DYNAMIC` when it ends in an id (see `src/app/ui/runs/[id]`).
3. **Menu.** `src/lib/nav.json`, or its `leftOut` with a reason. A page with sub-pages lists them as `children`; the
   first is at the parent's own address, and the tabs across the top come from the same list.
4. **Fixtures.** `fixtures/<area>/*.json` with invented data (this repo is public), listed in that folder's
   `index.json`. A Python test holds each to its route's model.
5. **Tests.** `e2e/<area>.spec.ts` over what a person does there. Any script error or blocked inline script fails.

## Patterns to reuse

- Filters, sort, page and the open item live in the address: `useUrlState`.
- A list whose rows open: `useListPanel`, `rowProps`, `RowLink`, `SidePanel`; the detail page's `Crumbs` takes the same
  list name. Keys: J and K step, Esc closes.
- A link whose address came from data: `ExtLink` (https only). HTML from the server's `render_markdown()`: `Markdown`.
- A write: `send`, which asks for the token when the API wants one. One at a time: disable the control until it answers.
- A queue a person labels: `useLabelQueue` and `LabelPage` (`src/app/ui/labelling`). `blind` keeps ids, which name
  repos, out of the address.
- Handing work to an agent: `useHandoff` and `HandoffBox`, or `CopyLine` for text the page already has.
- Charts: `Chart` with colours from `token()`, plus the numbers in words or a table.
