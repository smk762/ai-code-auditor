import type { Metadata } from "next";
import { NightPage } from "./NightPage";

export const metadata: Metadata = { title: "Night" };
export default function Page() { return <NightPage />; }
