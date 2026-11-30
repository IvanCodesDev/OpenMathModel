# Loaded only by the isolated Rscript runner, before its regular graphics packages.
# Observe the original devices and script. All dimensions below are in inches until
# the receipt is written in PostScript points (72/inch).
local({
    scratch <- Sys.getenv("OMM_R_FIGURE_LAYOUT")
    Sys.unsetenv(c("OMM_R_FIGURE_LAYOUT", "R_PROFILE_USER"))
    root <- paste0(normalizePath(getwd(), winslash = "/"), "/")
    devices <- new.env(parent = emptyenv())
    sequence_no <- 0L
    current <- function(id = grDevices::dev.cur()) devices[[as.character(as.integer(id))]]
    fallback <- function(value, default) if (length(value) && !is.na(value[1L])) value else default
    encode <- function(x) utils::URLencode(enc2utf8(x), reserved = TRUE, repeated = TRUE)
    label_value <- function(style) {
        if (is.null(names(style))) return(style[[1L]])
        # title() takes the last unnamed item in a named style list.
        items <- which(names(style) == "")
        if (!length(items)) stop("no label in style list")
        style[[items[length(items)]]]
    }

    open_device <- function(f, path_arg) {
        id <- as.integer(grDevices::dev.cur())
        if (id == 1L || id %in% f$.omm_previous_devices) return()
        filename <- f[[path_arg]]
        path <- file.path(normalizePath(dirname(filename), winslash = "/"), basename(filename))
        if (!startsWith(path, root)) return()
        d <- new.env(parent = emptyenv())
        d$path <- substring(path, nchar(root) + 1L)
        d$onefile <- isTRUE(f$onefile)
        d$pages <- list()
        devices[[as.character(id)]] <- d
    }

    new_page <- function() {
        d <- current()
        if (is.null(d)) return()
        p <- new.env(parent = emptyenv())
        p$rows <- list()
        p$partial <- FALSE
        p$grid <- FALSE
        p$named_grid_text <- FALSE
        d$pages[[length(d$pages) + 1L]] <- p
    }
    page <- function() {
        d <- current()
        if (is.null(d)) return(NULL)
        if (!length(d$pages)) new_page()
        d$pages[[length(d$pages)]]
    }
    add_text <- function(p, role, text, box, clip = NULL, corners = NULL) {
        coords <- c(box, clip, corners)
        if (!all(is.finite(coords))) stop("unmeasurable text")
        if (role == "legend.key" || (box[1] < box[3] && box[2] < box[4])) {
            p$rows[[length(p$rows) + 1L]] <- paste(
                role, encode(text), paste(sprintf("%.8f", 72 * coords), collapse = "\t"), sep = "\t")
        }
    }

    # title() and top mtext() use R's normalized plot/inner coordinates, margin
    # lines and active font. Restrict measurements to the visible clipping region.
    base_box <- function(p, role, text, outer, at, line, adj, padj, cex, font, col, extra) {
        if (is.na(text) || !nzchar(trimws(text)) || is.na(col) || grDevices::col2rgb(col, alpha = TRUE)[4L] == 0)
            return()
        coord <- if (outer) "nic" else "npc"
        x <- if (is.finite(at)) graphics::grconvertX(at, if (outer) "nic" else "user", "inches")
             else graphics::grconvertX(adj, coord, "inches")
        y <- graphics::grconvertY(1, coord, "inches") +
             line * diff(graphics::grconvertY(c(0, 1), "lines", "inches"))
        # Only forward graphics parameters that affect device font metrics.
        pars <- c(list(s = text, units = "inches", cex = cex, font = font),
                  extra[intersect(names(extra), c("family", "ps", "lheight"))])
        w <- do.call(graphics::strwidth, pars)
        h <- do.call(graphics::strheight, pars)
        xpd <- if (is.null(extra$xpd)) graphics::par("xpd") else extra$xpd
        clip <- if (outer || is.na(xpd)) "ndc" else "nfc"
        cx <- graphics::grconvertX(c(0, 1), clip, "inches")
        cy <- graphics::grconvertY(c(0, 1), clip, "inches")
        add_text(p, role, text, c(max(cx[1], x - adj * w), max(cy[1], y - padj * h),
                                 min(cx[2], x + (1 - adj) * w), min(cy[2], y + (1 - padj) * h)))
    }

    font_metrics <- function(cex, font, extra = list()) {
        pars <- c(list(units = "inches", cex = cex, font = font),
                  extra[intersect(names(extra), c("family", "ps", "lheight"))])
        list(font = font,
             width = function(s) do.call(graphics::strwidth, c(list(s = s), pars)),
             height = function(s) do.call(graphics::strheight, c(list(s = s), pars)))
    }
    device_text <- function(p, role, value, x, y, vertical, adj, padj, m, clip) {
        math <- is.expression(value) || is.language(value)
        if (math && !is.expression(value)) value <- as.expression(list(value))
        text <- if (math) paste(deparse(value[[1L]]), collapse = " ") else value
        if (is.na(text) || !nzchar(trimws(text))) return()
        lines <- if (math) text else strsplit(paste0(text, "\n"), "\n", fixed = TRUE)[[1L]]
        advance <- if (length(lines) > 1L) m$height("M\nM") - m$height("M") else 0
        box <- NULL
        for (j in seq_along(lines)) {
            s <- lines[j]
            if (!nzchar(trimws(s))) next
            if (math) {
                w <- m$width(value)
                h <- m$height(value)
                lo <- -adj * w
                bottom <- -fallback(padj, .5) * h
            } else {
                clean <- trimws(s)
                glyph <- switch(as.character(m$font), "1" = clean, "2" = call("bold", clean),
                                "3" = call("italic", clean), "4" = call("bolditalic", clean))
                if (is.null(glyph)) stop("unsupported font face")
                # Native plotmath metrics give the actual glyph descent without
                # changing the device or initialising grid on a base plot.
                anchor <- quote("M"^"M")
                height <- function(g) m$height(as.expression(list(g)))
                cap <- height(anchor)
                h <- height(glyph)
                if (h > cap) stop("unsupported glyph height")
                depth <- height(call("paste", anchor, glyph)) - cap
                lo <- m$width(sub("^(\\s*).*", "\\1", s, perl = TRUE)) - adj * m$width(s)
                w <- m$width(clean)
                v <- fallback(padj, .5)
                bottom <- if (is.na(padj) && length(lines) == 1L) -h/2 else
                    ((1-v)*(length(lines)-1L) - j+1L)*advance - v*m$height(s) - depth
            }
            bounds <- if (vertical) c(x-bottom-h, y+lo, x-bottom, y+lo+w)
                      else c(x+lo, y+bottom, x+lo+w, y+bottom+h)
            box <- if (is.null(box)) bounds else
                c(pmin(box[1:2], bounds[1:2]), pmax(box[3:4], bounds[3:4]))
        }
        if (!is.null(box)) add_text(p, role, text, box, clip)
    }

    base_axis <- function(f, p, axis) {
        label <- f[[paste0(axis, "lab")]]
        if (!length(label)) return()
        extra <- evalq(list(...), f)
        pars <- graphics::par(c("adj", "cex.lab", "col.lab", "font.lab", "mgp", "mex", "ylbias", "xpd"))
        overrides <- intersect(names(pars), names(extra))
        pars[overrides] <- extra[overrides]
        style <- if (is.list(label) && !is.expression(label)) label else list(label)
        value <- label_value(style)
        col <- if (is.null(style$col)) pars$col.lab else style$col
        if (is.na(col) || grDevices::col2rgb(col, alpha = TRUE)[4L] == 0L) return()
        font <- fallback(style$font, pars$font.lab)
        metrics <- font_metrics(fallback(style$cex, pars$cex.lab), font, extra)
        outer <- isTRUE(as.logical(f$outer))
        coord <- if (outer) "nic" else "npc"
        clip_coord <- if (outer || is.na(pars$xpd)) "ndc" else "nfc"
        cx <- graphics::grconvertX(c(0, 1), clip_coord, "inches")
        cy <- graphics::grconvertY(c(0, 1), clip_coord, "inches")
        clip <- c(cx[1], cy[1], cx[2], cy[2])
        horizontal <- axis == "x"
        along <- if (horizontal) graphics::grconvertX else graphics::grconvertY
        normal <- if (horizontal) graphics::grconvertY else graphics::grconvertX
        center <- along(pars$adj, coord, "inches")
        edge <- normal(0, coord, "inches")
        spacing <- diff(normal(c(0, 1), "lines", "inches"))
        bias <- if (horizontal) 1 - pars$ylbias else pars$ylbias
        line <- fallback(f$line, pars$mgp[1L]) + bias / pars$mex

        is_math <- is.expression(value) || is.language(value)
        if (is.language(value) && !is.expression(value)) value <- as.expression(list(value))
        if (!is_math && !is.character(value)) {
            if (!is.atomic(value) || is.object(value)) stop("unsupported axis label")
            value <- as.character(value)
        }
        for (i in seq_len(if (is_math) 1L else length(value))) {
            distance <- line + (if (horizontal) i - 1L else 1L - i)
            origin <- edge - distance * spacing
            device_text(p, paste0("axis.", axis), value[i],
                        if (horizontal) center else origin, if (horizontal) origin else center,
                        !horizontal, pars$adj, 0, metrics, clip)
        }
    }

    clip_region <- function(xpd) if (is.na(xpd)) "ndc" else if (xpd) "nfc" else "npc"
    region_box <- function(region) {
        x <- graphics::grconvertX(c(0, 1), region, "inches")
        y <- graphics::grconvertY(c(0, 1), region, "inches")
        c(x[1], y[1], x[2], y[2])
    }

    base_ticks <- function(f, p) {
        if (!length(f$.omm_at) || identical(f$labels, FALSE)) return()
        side <- f$side
        horizontal <- side %in% c(1L, 3L)
        extra <- evalq(list(...), f)
        pars <- graphics::par(c("las", "mgp", "mex", "ylbias", "xpd", "font.axis", "cex.axis", "col.axis"))
        overrides <- intersect(names(pars), names(extra))
        pars[overrides] <- extra[overrides]
        if (is.na(pars$col.axis) || grDevices::col2rgb(pars$col.axis, alpha=TRUE)[4L] == 0L) return()
        perp <- if (horizontal) pars$las %in% 2:3 else pars$las %in% 1:2
        vertical <- if (horizontal) perp else !perp
        m <- font_metrics(pars$cex.axis, fallback(f$font, pars$font.axis), extra)
        along <- if (horizontal) graphics::grconvertX else graphics::grconvertY
        normal <- if (horizontal) graphics::grconvertY else graphics::grconvertX
        direction <- if (side <= 2L) -1 else 1
        edge <- normal(as.integer(side > 2L), if (isTRUE(f$outer)) "nic" else "npc", "inches")
        pitch <- diff(normal(c(0,1), "lines", "inches"))
        base <- if (is.finite(f$pos)) normal(f$pos, "user", "inches") else edge
        line <- pars$mgp[2L] + if (is.finite(f$pos)) 0 else fallback(f$line, 0)
        bias <- if (perp) 0 else if (side %in% c(1,4)) 1-pars$ylbias else pars$ylbias
        origin <- base + direction * (line + bias/pars$mex) * pitch
        adj <- fallback(f$hadj, if (perp) as.numeric(side <= 2L) else .5)
        at <- if (is.null(f$at)) f$.omm_at else f$at
        labels <- f$labels
        if (is.logical(labels) || !length(labels)) labels <- at
        if (is.numeric(labels)) labels <- format(labels, trim=TRUE, digits=7)
        pos <- along(at, "user", "inches")
        limit <- sort(along(c(0,1), clip_region(pars$xpd), "inches"))
        eps <- diff(limit) * 2^-23
        span <- if (perp) m$height else m$width
        gap <- fallback(f$gap.axis, if (perp) .25 else 1) * span("m")
        last <- along(-1, "nfc", "inches")
        clip <- region_box("ndc")
        padj <- rep_len(f$padj, length(at))[order(order(at))]
        for (i in order(pos)) {
            at_in <- pos[i]
            if (!is.finite(at_in) || at_in < limit[1]-eps || at_in > limit[2]+eps) next
            label <- labels[i]
            if (!is.expression(labels)) {
                if (is.na(label)) next
                half <- span(label)/2
                # Base graphics suppresses crowded strings while processing
                # ticks in device order, including on reversed and log axes.
                if (at_in-half-last < gap) next
                last <- at_in+half
            }
            role <- paste0(if (is.character(f$labels)) "category." else "tick.", if (horizontal) "x" else "y")
            device_text(p, role, label,
                        if (horizontal) at_in else origin, if (horizontal) origin else at_in,
                        vertical, adj, fallback(padj[i], if (perp) .5 else 0), m, clip)
        }
    }

    base_legend <- function(f, p) {
        if (!isTRUE(f$plot)) return()
        clip <- region_box(clip_region(if (evalq(missing(xpd), f)) graphics::par("xpd") else f$xpd))
        x <- function(pos) graphics::grconvertX(if (f$xlog) 10^pos else pos, "user", "inches")
        y <- function(pos) graphics::grconvertY(if (f$ylog) 10^pos else pos, "user", "inches")
        if (f$bty != "n" && !is.na(f$bg) && grDevices::col2rgb(f$bg, alpha=TRUE)[4L] == 255L) {
            xx <- sort(x(c(f$left, f$left+f$w)))
            yy <- sort(y(c(f$top-f$h, f$top)))
            add_text(p, "legend.frame", paste(f$legend, collapse=" / "), c(xx[1],yy[1],xx[2],yy[2]), clip)
        }
        entry <- function(value, xx, yy, adj, cex, font, col) {
            if (!length(value) || is.na(col) || grDevices::col2rgb(col, alpha=TRUE)[4L] == 0L) return()
            device_text(p, "legend", value, x(xx), y(yy), FALSE, adj[1], adj[2],
                        font_metrics(cex, fallback(font, graphics::par("font"))), clip)
        }
        entry(f$title, f$left + f$w*f$title.adj, f$top-f$ymaxtitle,
              c(f$title.adj, 0), f$title.cex, f$title.font, f$title.col)
        n <- length(f$legend)
        colors <- rep_len(f$text.col, n)
        fonts <- rep_len(f$text.font, n)
        visible <- function(col) length(col) && !is.na(col) && grDevices::col2rgb(col,alpha=TRUE)[4L] > 0
        # These endpoints are the ones legend() has just used, before adding
        # the text gap. A centered marker is informative even without a line.
        end <- f$xt - f$x.intersp * f$xc
        for (i in seq_len(n)) {
            xx <- yy <- numeric()
            if (f$do.lines && f$ok.l[i] && f$lwd[i] > 0 && !f$lty[i] %in% c(0,"blank") &&
                visible(f$col[i])) {
                xx <- c(end[i]-f$seg.len[i]*f$xchar[i], end[i])
                yy <- rep(f$yt[i], 2)
            }
            if (f$has.pch && f$ok[i] && f$pt.cex[i] > 0 &&
                (visible(f$col[i]) || visible(f$pt.bg[i]))) {
                px <- if (f$merge && f$do.lines) end[i]-f$seg.len[i]*f$xchar[i]/2 else end[i]
                xx <- c(xx, px)
                yy <- c(yy, f$yt[i])
            }
            if (f$mfill && (visible(rep_len(f$fill,n)[i]) || visible(rep_len(f$border,n)[i]))) {
                left <- end[i] - (if (f$do.lines) (f$seg.len[i]+f$x.off)*f$xchar[i] else 0) -
                        rep_len(f$dx.fill,n)[i]
                xx <- c(xx, left, left+rep_len(f$xbox,n)[i])
                yy <- c(yy, f$yt[i]+c(-.5,.5)*rep_len(f$ybox,n)[i])
            }
            if (length(xx)) {
                xb <- range(x(xx))
                yb <- range(y(yy))
                text <- if (is.expression(f$legend)) paste(deparse(f$legend[[i]]),collapse=" ") else f$legend[i]
                add_text(p, "legend.key", text, c(xb[1],yb[1],xb[2],yb[2]), clip)
            }
            entry(f$legend[i], f$xt[i], f$yt[i], f$adj, f$cex[i], fonts[i], colors[i])
        }
    }

    main_title <- function(f, p) {
        main <- f$main
        if (!length(main)) return()
        extra <- evalq(list(...), f)
        pars <- graphics::par(c("cex.main", "font.main", "col.main", "adj", "mar", "oma"))
        style <- if (is.list(main) && !is.expression(main)) main else list(main)
        labels <- label_value(style)
        if (!is.character(labels)) stop("unsupported title expression")
        cex <- fallback(style$cex, fallback(extra$cex.main, pars$cex.main))
        font <- fallback(style$font, fallback(extra$font.main, pars$font.main))
        col <- if (!is.null(style$col)) style$col else if (!is.null(extra$col.main)) extra$col.main else pars$col.main
        outer <- isTRUE(as.logical(f$outer))
        line <- fallback(f$line, (if (outer) pars$oma else pars$mar)[3L] / 2)
        for (i in seq_along(labels)) {
            base_box(p, if (outer) "outer.main" else "panel.main", labels[i], outer, NA_real_,
                     line + (length(labels) + 1) / 2 - i, fallback(extra$adj, pars$adj),
                     if (is.finite(f$line)) 0 else 0.5, cex, font, col, extra)
        }
    }

    top_margin <- function(f, p) {
        if (!any(f$side == 3L)) return()
        extra <- evalq(list(...), f)
        pars <- graphics::par(c("las", "mex", "ylbias", "cex", "font", "col"))
        if (!is.character(f$text) || fallback(extra$las, pars$las) %in% 2:3)
            stop("unsupported top margin text")
        # mtext recycles its arguments and uses absolute cex, even in mfrow layouts.
        args <- list(text = f$text, side = f$side, line = f$line, outer = f$outer, at = f$at,
                     adj = f$adj, padj = f$padj, cex = f$cex, font = f$font, col = f$col)
        args <- lapply(args, rep_len, max(lengths(args)))
        for (i in which(args$side == 3L)) {
            base_box(p, "top.margin", args$text[i], isTRUE(as.logical(args$outer[i])), args$at[i],
                     args$line[i] + pars$ylbias / pars$mex, fallback(args$adj[i], 0.5),
                     fallback(args$padj[i], 0), fallback(args$cex[i], pars$cex) / pars$cex,
                     fallback(args$font[i], pars$font), fallback(args$col[i], pars$col), extra)
        }
    }

    grid_role <- function(name, vp) {
        loc <- paste(name, vp, sep = "::")
        if (grepl("(^|[.:_-])(xlab(el)?|axis[._-]title[._-]x)([.:_-]|$)", loc)) return("axis.x")
        if (grepl("(^|[.:_-])(ylab(el)?|axis[._-]title[._-]y)([.:_-]|$)", loc)) return("axis.y")
        if (grepl("(^|::)guide-box[.:-]|[.]legend[.]|(^|[._-])key[.]text[.]|^legend([.:-]|$)", loc))
            return("legend")
        if (grepl("(^|::)axis-[bt][.-]|ticklabels[.](bottom|top)[.]|^tick[.]x([.:]|$)", loc)) return("tick.x")
        if (grepl("(^|::)axis-[lr][.-]|ticklabels[.](left|right)[.]|^tick[.]y([.:]|$)", loc)) return("tick.y")
        named <- grepl("(^|[._-])(title|subtitle|main|sub)([._-]|$)|[.]textr?[.]strip[.]", name,
                       ignore.case = TRUE) && !grepl("^(axis|legend|guide)[._-]", name)
        if (named || grepl("(^|::)(title|subtitle)([.-]|$)|(^|::)strip-[trbl]([.-]|$)", vp)) "grid.title"
    }

    grid_clip <- function() {
        active <- grid:::grid.Call(grid:::C_currentViewport)
        if (length(active$cliprect) != 4L || active$rotation != 0 ||
            !is.null(active$clippath) || !is.null(active$resolvedmask)) stop("unsupported grid transform")
        cx <- sort(graphics::grconvertX(active$cliprect[c(1,3)], "device", "inches"))
        cy <- sort(graphics::grconvertY(active$cliprect[c(2,4)], "device", "inches"))
        size <- grDevices::dev.size("in")
        c(max(0, cx[1]), max(0, cy[1]), min(size[1], cx[2]), min(size[2], cy[2]))
    }
    grid_corners <- function(x) {
        angle <- x$rot * pi / 180
        x$rot <- 0
        corners <- grid::grobPoints(x, closed = TRUE)[[1L]]
        if (!length(corners$x)) stop("unmeasurable grid text")
        pos <- grid::deviceLoc(grid::unit(corners$x, "inches"), grid::unit(corners$y, "inches"), valueOnly=TRUE)
        if (angle == 0) return(cbind(pos$x, pos$y))
        center <- grid::deviceLoc(x$x, x$y, valueOnly=TRUE)
        dx <- pos$x-center$x
        dy <- pos$y-center$y
        cbind(center$x + dx*cos(angle) - dy*sin(angle), center$y + dx*sin(angle) + dy*cos(angle))
    }
    bbox <- function(quad) c(min(quad[,1]), min(quad[,2]), max(quad[,1]), max(quad[,2]))
    grid_intersects <- function(a, b) {
        if (any(pmin(a$box[3:4], b$box[3:4]) < pmax(a$box[1:2], b$box[1:2]))) return(FALSE)
        if (!a$tilted && !b$tilted) return(TRUE)
        # A rotated pair can occupy disjoint strips inside intersecting bounding boxes.
        for (corners in list(a$corners, b$corners)) {
            for (i in 1:2) {
                edge <- corners[i+1L,] - corners[i,]
                normal <- c(-edge[2], edge[1])
                first <- range(a$corners %*% normal)
                second <- range(b$corners %*% normal)
                if (min(first[2], second[2]) < max(first[1], second[1])) return(FALSE)
            }
        }
        TRUE
    }
    grid_background <- function(f, p) {
        x <- f$x
        role <- if (grepl("(^|[.])panel[.]background([.]|$)", x$name)) "panel"
                else if (grepl("(^|[.])legend[.]background([.]|$)", x$name)) "legend.frame"
        if (is.null(role)) return()
        p$grid <- TRUE
        gp <- grid::get.gpar()
        if (!is.character(gp$fill) || length(gp$fill) != 1L || is.na(gp$fill) || gp$alpha != 1 ||
            grDevices::col2rgb(gp$fill, alpha=TRUE)[4L] != 255L) return()
        clip <- grid_clip()
        x$vp <- x$gp <- NULL
        corners <- grid::grobPoints(x, closed=TRUE)[[1L]]
        pos <- grid::deviceLoc(grid::unit(corners$x,"inches"), grid::unit(corners$y,"inches"), valueOnly=TRUE)
        add_text(p, role, x$name, bbox(cbind(pos$x,pos$y)), clip)
    }
    grid_text <- function(f, p) {
        p$grid <- TRUE
        x <- f$x
        role <- grid_role(x$name, paste(as.character(grid::current.vpPath()), collapse = "::"))
        if (is.null(role) || !length(x$label)) return()
        clip <- grid_clip()
        gp <- grid::get.gpar()
        # Sizing a scalar copy uses the active font on this viewport.
        if (any(vapply(gp[c("fontsize","font","fontfamily","cex","lineheight")],
                     function(s) length(unique(s)) > 1L, logical(1)))) stop("mixed grid font metrics")
        x$vp <- x$gp <- NULL
        n <- max(length(x$x), length(x$y))
        accepted <- list()
        item <- function(v,i) if (length(v)) v[(i-1L) %% length(v) + 1L] else v
        for (i in seq_len(n)) {
            g <- x
            for (field in c("x","y","label","rot","hjust","vjust")) g[[field]] <- item(x[[field]],i)
            text <- if (is.expression(g$label) && role != "grid.title") paste(deparse(g$label[[1L]]), collapse=" ")
                    else if (is.atomic(g$label) && !is.expression(g$label)) as.character(g$label)
                    else stop("unsupported grid label")
            if (is.na(text) || !nzchar(trimws(text))) next
            corners <- grid_corners(g)
            box <- bbox(corners)
            if (isTRUE(g$check.overlap)) {
                # Grid culls within a vector, in draw order, before clipping.
                candidate <- list(box = box, corners = corners, tilted = g$rot %% 90 != 0)
                if (any(vapply(accepted, grid_intersects, logical(1), b = candidate))) next
                accepted[[length(accepted)+1L]] <- candidate
            }
            col <- item(gp$col,i)
            if (is.na(col) || item(gp$alpha,i) == 0 || grDevices::col2rgb(col,alpha=TRUE)[4L] == 0L) next
            if (role != "grid.title" && is.character(g$label)) {
                lines <- strsplit(text, "\n", fixed=TRUE)[[1L]]
                if (!grepl("\n", text, fixed=TRUE) && trimws(text) != text) {
                    # Spaces have advance but no ink. Keep the original justification.
                    prefix <- sub("^(\\s*).*", "\\1", text, perl=TRUE)
                    widths <- grid::convertWidth(grid::stringWidth(c(text, trimws(text), prefix)),
                                                 "inches", valueOnly=TRUE)
                    shift <- widths[3] - grid:::resolveHJust(g$just, g$hjust) * (widths[1]-widths[2])
                    angle <- g$rot*pi/180
                    g$x <- g$x + grid::unit(shift*cos(angle), "inches")
                    g$y <- g$y + grid::unit(shift*sin(angle), "inches")
                    g$label <- trimws(text)
                    corners <- grid_corners(g)
                    box <- bbox(corners)
                } else if (length(lines) > 1 && any(lines != trimws(lines)) &&
                           any(c(clip[1:2]-box[1:2], box[3:4]-clip[3:4]) > .5/72))
                    stop("unverified padded multiline text")
            }
            if (role == "grid.title")
                add_text(p, role, text, c(pmax(box[1:2],clip[1:2]), pmin(box[3:4],clip[3:4])))
            else add_text(p, role, text, box, clip,
                          if (g$rot %% 90 != 0 && !startsWith(role,"axis.")) as.vector(t(corners)))
            p$named_grid_text <- TRUE
        }
    }

    close_device <- function(f) {
        id <- as.integer(f$which)
        d <- current(id)
        if (is.null(d) || id %in% grDevices::dev.list()) return()
        devices[[as.character(id)]] <- NULL
        n <- length(d$pages)
        if (!n || (n > 1L && d$onefile)) return()
        # A literal path on a bitmap device is overwritten on each new page.
        paths <- if (grepl("%", d$path, fixed = TRUE)) sprintf(d$path, seq_len(n)) else rep(d$path, n)
        for (i in which(!duplicated(paths, fromLast = TRUE))) {
            file <- paste0(root, paths[i])
            if (!file.exists(file) || !startsWith(normalizePath(file, winslash = "/"), root)) next
            p <- d$pages[[i]]
            sequence_no <<- sequence_no + 1L
            stem <- file.path(scratch, sprintf("page-%010d", sequence_no))
            if ("sha256sum" %in% getNamespaceExports("tools")) {
                hash <- unname(tools::sha256sum(file))
            } else {
                if (!file.copy(file, paste0(stem, ".bin"))) next
                hash <- "snapshot"
            }
            complete <- length(p$rows) > 0L && !p$partial && (!p$grid || p$named_grid_text)
            head <- paste(encode(paths[i]), hash, if (complete) "complete" else "partial", sep = "\t")
            writeLines(c(head, unlist(p$rows, use.names = FALSE)), paste0(stem, ".tsv"), useBytes = TRUE)
        }
    }

    # Package-load hooks cover qualified calls and functions imported by plotting
    # packages. A failed observation must never change the user's graphics or exit code.
    observe <- function(pkg, name, callback, after = FALSE, drawing = FALSE, before = NULL,
                        capture_at = FALSE, at = NULL) {
        handler <- if (drawing) function(f) {
            p <- page()
            if (!is.null(p)) tryCatch(callback(f, p), error = function(e) p$partial <- TRUE)
        } else callback
        hook <- substitute(tryCatch(suppressWarnings(H(environment())), error = function(e) NULL),
                           list(H = handler))
        if (capture_at) hook <- substitute({ .omm_at <- returnValue(); H }, list(H=hook))
        args <- list(what = name, where = asNamespace(pkg), print = FALSE)
        if (!is.null(at)) args$at <- at
        args[[if (after) "exit" else "tracer"]] <- call("quote", hook)
        if (!is.null(before)) args$tracer <- call("quote", before)
        suppressMessages(do.call(trace, args))
    }
    watch_device <- function(pkg, name, path_arg = "filename") {
        # Exit hooks also run when opening a file throws. Do not reassign an
        # already-open device's titles to that failed destination.
        observe(pkg, name, function(f) open_device(f, path_arg), after = TRUE,
                before = quote(.omm_previous_devices <- as.integer(grDevices::dev.list())))
    }
    on_load <- function(pkg, install) {
        if (pkg %in% loadedNamespaces()) install()
        else setHook(packageEvent(pkg, "onLoad"), function(...) install())
    }
    on_load("grDevices", function() {
        for (fn in c("png", "jpeg", "svg")) watch_device("grDevices", fn)
        observe("grDevices", "dev.off", close_device, after = TRUE)
    })
    on_load("ragg", function() watch_device("ragg", "agg_png"))
    on_load("svglite", function() watch_device("svglite", "svglite", "file"))
    on_load("graphics", function() {
        setHook("before.plot.new", function() {
            if (!is.null(current()) && graphics::par("page")) new_page()
        })
        observe("graphics", "title", function(f, p) {
            for (axis in c("x", "y"))
                tryCatch(base_axis(f, p, axis), error = function(e) p$partial <- TRUE)
            main_title(f, p)
        }, after = TRUE, drawing = TRUE)
        observe("graphics", "mtext", top_margin, after = TRUE, drawing = TRUE)
        observe("graphics", "axis", base_ticks, after = TRUE, drawing = TRUE, capture_at = TRUE)
        # legend(xpd=...) registers its own on.exit to restore clipping. Observe
        # the computed text positions just before it returns its layout list.
        observe("graphics", "legend", base_legend, drawing = TRUE,
                at = length(body(graphics::legend)))
    })
    on_load("grid", function() {
        setHook("before.grid.newpage", new_page)
        observe("grid", "drawDetails.text", grid_text, drawing = TRUE)
        observe("grid", "drawDetails.rect", grid_background, drawing = TRUE)
    })
})
