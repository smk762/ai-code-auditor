import type { Metadata } from "next";
import { PackLoopPage } from "./PackLoopPage";

export const metadata: Metadata = { title: "Pack loop" };
export default function Page() { return <PackLoopPage />; }
