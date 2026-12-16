import type { Metadata } from "next";
import { TaggingPage } from "./TaggingPage";

export const metadata: Metadata = { title: "Tagging" };
export default function Page() { return <TaggingPage />; }
