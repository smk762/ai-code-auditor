import type { Metadata } from "next";
import { GatesPage } from "./GatesPage";

export const metadata: Metadata = { title: "Reliability gates" };
export default function Page() { return <GatesPage />; }
