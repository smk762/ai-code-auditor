import type { Metadata } from "next";
import { TagGrantsPage } from "./TagGrantsPage";

export const metadata: Metadata = { title: "Tagging" };
export default function Page() { return <TagGrantsPage />; }
