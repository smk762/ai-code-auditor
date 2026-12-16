import type { Metadata } from "next";
import { TopologyPage } from "./TopologyPage";

export const metadata: Metadata = { title: "Ecosystem map" };
export default function Page() { return <TopologyPage />; }
