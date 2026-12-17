import type { APIRoute } from "astro"
import { fetchMarkers, fetchPoints } from "../../lib/bucket"

// Map points and markers for the home page heatmap, fetched client-side so
// they are not serialized into the HTML (which was ~14 MB).
export const GET: APIRoute = async () => {
	const [
		needlePoints,
		encampmentPoints,
		wastePoints,
		needleMarkers,
		encampmentMarkers,
		wasteMarkers,
	] = await Promise.all([
		fetchPoints("needles"),
		fetchPoints("encampments"),
		fetchPoints("waste"),
		fetchMarkers("needles"),
		fetchMarkers("encampments"),
		fetchMarkers("waste"),
	])
	return new Response(
		JSON.stringify({
			needlePoints,
			encampmentPoints,
			wastePoints,
			needleMarkers,
			encampmentMarkers,
			wasteMarkers,
		}),
		{
			headers: {
				"Content-Type": "application/json; charset=utf-8",
				"Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
			},
		},
	)
}
