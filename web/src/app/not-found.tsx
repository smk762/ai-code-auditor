import { AppLink } from "@/components/AppLink";

export default function NotFound() {
  return (
    <div className="empty">
      <h1>No such page</h1>
      <p>The menu lists every page, or go to the <AppLink href="/">Overview</AppLink>.</p>
    </div>
  );
}
