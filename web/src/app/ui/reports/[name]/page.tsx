import type { Metadata } from "next";
import { ReportPage } from "../ReportPage";

export const metadata: Metadata = { title: "Report" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ name: "_" }];
export default function Page() { return <ReportPage />; }
