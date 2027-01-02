import {
  Activity, BookOpen, Blocks, Bot, Bug, CircleDollarSign, Code, FlaskConical, FolderGit2, Gauge, GitCommitHorizontal,
  GitPullRequest, Inbox, KeyRound, LayoutDashboard, ListChecks, type LucideIcon, Moon, Network, Package, PiggyBank, Play, Plug,
  Repeat, ScrollText, Shapes, ShieldCheck, Signpost, Tag, Timer, TriangleAlert,
} from "lucide-react";

/** The menu's icons, by the name nav.json uses (a test holds the two together). */
export const ICONS: Record<string, LucideIcon> = {
  activity: Activity, "book-open": BookOpen, blocks: Blocks, bot: Bot, bug: Bug, "circle-dollar-sign": CircleDollarSign, code: Code,
  "flask-conical": FlaskConical, "folder-git-2": FolderGit2, gauge: Gauge, "git-commit-horizontal": GitCommitHorizontal,
  "git-pull-request": GitPullRequest, inbox: Inbox, "key-round": KeyRound, "layout-dashboard": LayoutDashboard,
  "list-checks": ListChecks, moon: Moon, network: Network, package: Package, "piggy-bank": PiggyBank, play: Play,
  plug: Plug, repeat: Repeat, "scroll-text": ScrollText, shapes: Shapes, "shield-check": ShieldCheck, signpost: Signpost, tag: Tag,
  timer: Timer, "triangle-alert": TriangleAlert,
};

export function Icon({ name }: { name: string }) {
  const I = ICONS[name];
  return I ? <I size={16} strokeWidth={1.75} aria-hidden="true" /> : null;
}
