import { useInfiniteQuery, infiniteQueryOptions } from "@tanstack/react-query"
import { ExpandableOrderTracker } from "@/components/TrackerCard"
import { Skeleton } from "@/components/ui/skeleton"
import { useEffect, useRef } from "react"
import { api } from "@/lib/api/generated"

const trackerOrdersOptions = () =>
    infiniteQueryOptions({
        queryKey: ['trackerOrders'] as const,
        queryFn: async ({ pageParam = 0 }) => {
            return await api.api_TrackerOrders_list({
                queries: {
                    limit: 25,
                    offset: pageParam as number,
                }
            });
        },
        getNextPageParam: (lastPage, allPages) => {
            if (lastPage.next) {
                const totalLoaded = allPages.reduce((acc, page) => acc + (page.results?.length ?? 0), 0);
                return totalLoaded;
            }
            return undefined;
        },
        initialPageParam: 0,
    });

export default function TrackerPage() {
    const {
        data,
        isLoading,
        error,
        fetchNextPage,
        hasNextPage,
        isFetchingNextPage
    } = useInfiniteQuery(trackerOrdersOptions())

    const observerTarget = useRef<HTMLDivElement>(null)

    // Set up intersection observer for infinite scroll
    useEffect(() => {
        const observer = new IntersectionObserver(
            entries => {
                if (entries[0].isIntersecting && hasNextPage && !isFetchingNextPage) {
                    fetchNextPage()
                }
            },
            { threshold: 0.1 }
        )

        const currentTarget = observerTarget.current
        if (currentTarget) {
            observer.observe(currentTarget)
        }

        return () => {
            if (currentTarget) {
                observer.unobserve(currentTarget)
            }
        }
    }, [fetchNextPage, hasNextPage, isFetchingNextPage])

    if (isLoading) return <div className="container mx-auto p-6"><Skeleton className="h-32 w-full" /></div>
    if (error) {
        return <div className="container mx-auto p-6"><p className="text-destructive">Error loading orders</p></div>
    }

    // Flatten all pages of data
    const allOrders = data?.pages.flatMap(page => page.results) ?? []

    // Every order shows, including one with no work order yet (a repair received and
    // waiting): the customer still needs to see it arrived. The card says it hasn't
    // started rather than drawing stages.
    const visibleOrders = allOrders

    if (visibleOrders.length === 0 && !hasNextPage) {
        return (
            <div className="text-center py-10">
                <p className="text-muted-foreground">No active orders to display</p>
            </div>
        )
    }

    return (
        <div className="container mx-auto p-6">
            {visibleOrders.map((order) => (
                <ExpandableOrderTracker
                    key={order.id}
                    orderId={order.id.toString()}
                    orderName={order.name}
                    companyName={order.company_name ?? undefined}
                    estimatedCompletion={order.estimated_completion}
                    orderStatus={order.order_status_code}
                    gateInfo={order.gate_info}
                    latestNote={order.latest_note}
                    shipments={order.shipments}
                    stages={(order.process_stages ?? []).map((stage: any) => ({
                        name: stage.name,
                        timestamp: stage.timestamp,
                        is_completed: stage.is_completed,
                        is_current: stage.is_current,
                    }))}
                />
            ))}

            {/* Intersection observer target for infinite scroll */}
            <div ref={observerTarget} className="h-10 flex items-center justify-center">
                {isFetchingNextPage && <Skeleton className="h-32 w-full" />}
            </div>
        </div>
    )
}
