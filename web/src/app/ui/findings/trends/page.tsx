import type { Metadata } from "next";
import { TrendsPage } from "./TrendsPage";

export const metadata: Metadata = { title: "Findings over time" };
export default function Page() { return <TrendsPage />; }
