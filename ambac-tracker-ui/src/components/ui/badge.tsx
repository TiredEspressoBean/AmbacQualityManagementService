import * as React from "react"
import { Slot } from "@radix-ui/react-slot"
import { cva, type VariantProps } from "class-variance-authority"

import { cn } from "@/lib/utils"

const badgeVariants = cva(
  "inline-flex items-center justify-center rounded-md border px-2 py-0.5 text-xs font-medium w-fit whitespace-nowrap shrink-0 [&>svg]:size-3 gap-1 [&>svg]:pointer-events-none focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:ring-[3px] aria-invalid:ring-destructive/20 dark:aria-invalid:ring-destructive/40 aria-invalid:border-destructive transition-[color,box-shadow] overflow-hidden",
  {
    variants: {
      variant: {
        default:
          "border-transparent bg-primary text-primary-foreground [a&]:hover:bg-primary/90",
        secondary:
          "border-transparent bg-secondary text-secondary-foreground [a&]:hover:bg-secondary/90",
        destructive:
          // Solid fill with its foreground token in both themes: white on a 60%-alpha
          // red over a light tab measured 2.15:1 (walk 2026-12-03).
          "border-transparent bg-destructive text-destructive-foreground [a&]:hover:bg-destructive/90 focus-visible:ring-destructive/20 dark:focus-visible:ring-destructive/40",
        outline:
          "text-foreground [a&]:hover:bg-accent [a&]:hover:text-accent-foreground",
        // Soft tones (UQMES), the status badges' look: a token tint and border,
        // foreground text that reads in both themes, the icon in the token's colour.
        // Any badge can use them; StatusBadge only picks one.
        success:
          "border-success/40 bg-success/15 text-foreground [&>svg]:text-success [a&]:hover:bg-success/25",
        warning:
          "border-warning/40 bg-warning/15 text-foreground [&>svg]:text-warning [a&]:hover:bg-warning/25",
        info:
          "border-info/40 bg-info/15 text-foreground [&>svg]:text-info [a&]:hover:bg-info/25",
        danger:
          "border-destructive/40 bg-destructive/15 text-foreground [&>svg]:text-destructive [a&]:hover:bg-destructive/25",
        muted:
          "border-border bg-muted text-foreground [&>svg]:text-muted-foreground [a&]:hover:bg-muted/80",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
)

function Badge({
  className,
  variant,
  asChild = false,
  ...props
}: React.ComponentProps<"span"> &
  VariantProps<typeof badgeVariants> & { asChild?: boolean }) {
  const Comp = asChild ? Slot : "span"

  return (
    <Comp
      data-slot="badge"
      className={cn(badgeVariants({ variant }), className)}
      {...props}
    />
  )
}

export { Badge, badgeVariants }
