import type { Metadata } from "next";
import { TimersPage } from "./TimersPage";

export const metadata: Metadata = { title: "Timers" };
export default function Page() { return <TimersPage />; }
