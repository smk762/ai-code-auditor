import nav from "./nav.json";

/** `also`: other addresses whose pages sit here, such as a pack's page (/ui/packs/<id>) under Work. */
export type NavChild = { href: string; label: string; also?: string[] };
export type NavItem = NavChild & { icon: string; children?: NavChild[] };
export type NavGroup = { label: string; items: NavItem[] };

export const GROUPS: NavGroup[] = nav.groups;
export const LEFT_OUT: { path: string; why: string }[] = nav.leftOut;

const under = (path: string, href: string) => path === href || (href !== "/" && path.startsWith(`${href}/`));

export type Place = { group: NavGroup; item: NavItem; child?: NavChild };

/** Where a path sits in the menu: the deepest entry it is at or under (so /ui/trust/policy is Trust policy, not
 *  Trust, and /ui/packs/<id> is Work's Packs), or null for a page the menu doesn't hold. */
export function locate(path: string): Place | null {
  const at = path.replace(/\/+$/, "") || "/";
  let best: Place | null = null;
  let depth = -1;
  for (const group of GROUPS) for (const item of group.items) {
    if (under(at, item.href) && item.href.length > depth) { best = { group, item }; depth = item.href.length; }
    for (const child of item.children ?? []) for (const href of [child.href, ...(child.also ?? [])]) {
      // `>=`: a child at its parent's own address (a section's first page) is the more exact answer
      if (under(at, href) && href.length >= depth) { best = { group, item, child }; depth = href.length; }
    }
  }
  return best;
}
