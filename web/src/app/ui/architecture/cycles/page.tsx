import type { Metadata } from "next";
import { CyclesPage } from "./CyclesPage";

export const metadata: Metadata = { title: "Module cycles" };
export default function Page() { return <CyclesPage />; }
