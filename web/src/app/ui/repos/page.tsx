import type { Metadata } from "next";
import { ReposPage } from "./ReposPage";

export const metadata: Metadata = { title: "Repos" };
export default function Page() { return <ReposPage />; }
