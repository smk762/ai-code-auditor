import type { Metadata } from "next";
import { TagGrantsPage } from "./TagGrantsPage";

export const metadata: Metadata = { title: "Tag grants" };
export default function Page() { return <TagGrantsPage />; }
