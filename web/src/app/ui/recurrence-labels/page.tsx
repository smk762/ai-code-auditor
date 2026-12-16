import type { Metadata } from "next";
import { RecurrencePage } from "./RecurrencePage";

export const metadata: Metadata = { title: "Recurrence labels" };
export default function Page() { return <RecurrencePage />; }
