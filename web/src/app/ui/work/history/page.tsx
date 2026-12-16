import type { Metadata } from "next";
import { HistoryPage } from "./HistoryPage";

export const metadata: Metadata = { title: "Work history" };
export default function Page() { return <HistoryPage />; }
