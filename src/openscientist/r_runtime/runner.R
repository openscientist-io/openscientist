# Runs one piece of R code from a request file. See r_executor.py.
local({
  request <- jsonlite::read_json(commandArgs(trailingOnly = TRUE)[[1]])

  options(
    warn = 1,
    width = 120,
    readr.show_col_types = FALSE,
    readr.show_progress = FALSE,
    # readr would start one thread per core of the host, whatever the container's CPU limit.
    readr.num_threads = 1L,
    repr.plot.width = 7,
    repr.plot.height = 5
  )

  # ---- Data ----

  # What pandas reads as missing, so a table has the same gaps in both languages.
  missing_values <- c(
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN",
    "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"
  )

  read_parquet <- function(path) {
    csv <- tempfile(fileext = ".csv")
    log <- tempfile()
    on.exit(unlink(c(csv, log)))
    described <- suppressWarnings(system2(
      request$python, shQuote(c(request$parquet_to_csv, path.expand(path), csv)),
      stdout = TRUE, stderr = log
    ))
    if (!is.null(attr(described, "status"))) {
      stop("cannot read ", path, ": ", tail(readLines(log, warn = FALSE), 1), call. = FALSE)
    }
    layout <- jsonlite::fromJSON(described, simplifyMatrix = FALSE)
    frame <- readr::read_csv(
      csv, col_types = layout$types, na = layout$missing, trim_ws = FALSE,
      name_repair = "minimal", lazy = FALSE
    )[]
    for (name in names(layout$levels)) {
      frame[[name]] <- factor(frame[[name]], levels = layout$levels[[name]])
    }
    frame
  }

  # Types are guessed from the whole column, since a wrong guess turns later values into NA.
  read_table <- function(path) {
    if (is.null(path)) return(NULL)
    extension <- tolower(tools::file_ext(sub("\\.(gz|bz2|xz)$", "", path, ignore.case = TRUE)))
    tryCatch(
      switch(extension,
        csv = readr::read_csv(path, na = missing_values, guess_max = Inf)[],
        tsv = readr::read_tsv(path, na = missing_values, guess_max = Inf)[],
        txt = readr::read_delim(path, na = missing_values, guess_max = Inf)[],
        xls = ,
        xlsx = readxl::read_excel(path, na = missing_values, guess_max = 1048576),
        pq = ,
        parquet = read_parquet(path),
        json = tibble::as_tibble(jsonlite::fromJSON(path)),
        NULL
      ),
      error = function(e) {
        stop("cannot load `data` from ", basename(path), ": ", conditionMessage(e), call. = FALSE)
      }
    )
  }

  assign("data_files", request$data_files, envir = globalenv())
  assign("read_parquet", read_parquet, envir = globalenv())
  delayedAssign("data", read_table(request$data_path), assign.env = globalenv())

  # ---- Figures ----

  figure_devices <- 0L
  figure_device <- function(width = getOption("repr.plot.width"),
                            height = getOption("repr.plot.height"), ...) {
    figure_devices <<- figure_devices + 1L
    pages <- file.path(request$figures_dir, sprintf("%04d-%%04d.png", figure_devices))
    ragg::agg_png(pages, width = width, height = height, units = "in", res = request$figure_dpi)
  }
  options(device = figure_device)

  # ggplot2 falls back to its own colours for more groups than these.
  figure_colours <- unlist(request$figure_colours)
  options(ggplot2.discrete.colour = figure_colours, ggplot2.discrete.fill = figure_colours)
  palette(figure_colours)

  figure_size <- function() c(getOption("repr.plot.width"), getOption("repr.plot.height"))

  # A device keeps the size it was opened with, so a new size needs a new device.
  apply_figure_size <- function(before) {
    if (!identical(before, figure_size()) && names(dev.cur()) == "agg_png") dev.off()
  }

  # ---- Errors ----

  first_line <- function(call) {
    text <- deparse(call, nlines = 1L)[[1]]
    if (nchar(text) > 200) paste0(substr(text, 1, 200), "...") else text
  }

  # The calls between the evaluated expression and the error.
  calls_to_error <- function(calls) {
    evaluated <- which(vapply(calls, identical, logical(1), quote(eval(expression, globalenv()))))
    calls <- calls[seq_along(calls) > max(evaluated, 0L)]
    signalled <- which(vapply(calls, function(call) {
      first_line(call[[1]]) %in% c("stop", "abort", "rlang::abort", ".handleSimpleError")
    }, logical(1)))
    if (length(signalled)) calls <- calls[seq_len(signalled[[1]] - 1L)]
    vapply(calls, first_line, character(1))
  }

  fail <- function(error, trace = character()) {
    # The page still open may be half drawn, so it is not kept.
    finished <- list.files(request$figures_dir)
    graphics.off()
    unlink(file.path(request$figures_dir, setdiff(list.files(request$figures_dir), finished)))
    jsonlite::write_json(
      list(error = error, traceback = paste(trace, collapse = "\n")),
      request$error_file,
      auto_unbox = TRUE
    )
    quit(save = "no", status = 1)
  }

  # ---- Run ----

  expressions <- tryCatch(
    parse(text = request$code, keep.source = TRUE, encoding = "UTF-8"),
    error = function(e) fail(paste("Syntax error:", conditionMessage(e)))
  )
  lines <- vapply(attr(expressions, "srcref"), function(ref) ref[[1]], integer(1))

  for (index in seq_along(expressions)) {
    expression <- expressions[[index]]
    size <- figure_size()
    trace <- character()
    tryCatch(
      withCallingHandlers(
        {
          result <- withVisible(eval(expression, globalenv()))
          if (result$visible) print(result$value)
        },
        packageStartupMessage = function(m) tryInvokeRestart("muffleMessage"),
        error = function(e) trace <<- calls_to_error(sys.calls())
      ),
      error = function(e) {
        call <- conditionCall(e)
        place <- if (is.null(call)) "" else paste0(" in ", first_line(call))
        fail(paste0("Error on line ", lines[[index]], place, ": ", conditionMessage(e)), trace)
      }
    )
    apply_figure_size(size)
  }
  graphics.off()
})
