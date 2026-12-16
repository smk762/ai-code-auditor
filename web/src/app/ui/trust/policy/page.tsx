import type { Metadata } from "next";
import { PolicyPage } from "./PolicyPage";

export const metadata: Metadata = { title: "Trust policy" };
export default function Page() { return <PolicyPage />; }
