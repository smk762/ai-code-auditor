import type { Metadata } from "next";
import { HarmPage } from "./HarmPage";

export const metadata: Metadata = { title: "Harm review" };
export default function Page() { return <HarmPage />; }
