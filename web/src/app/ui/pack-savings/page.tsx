import type { Metadata } from "next";
import { SavingsPage } from "./SavingsPage";

export const metadata: Metadata = { title: "Pack savings" };
export default function Page() { return <SavingsPage />; }
