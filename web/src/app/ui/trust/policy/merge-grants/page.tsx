import type { Metadata } from "next";
import { MergeGrantsPage } from "./MergeGrantsPage";

export const metadata: Metadata = { title: "Merge grants" };
export default function Page() { return <MergeGrantsPage />; }
