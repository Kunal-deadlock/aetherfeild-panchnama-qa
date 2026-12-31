# Decisions and open tasks

## Stage 3 tasks (open; threshold unchanged at 0.3)

The `CROP_NOT_DETECTED` gate is an uncalibrated absolute NDVI > 0.3 pilot
default. It is not changed now. Baseline years show 21-85% of sampled
cropland pixels below 0.3 over the whole kharif season window, so normal
cropland can be over-excluded. Two tasks are deferred to Stage 3:

1. **Date-matched below-0.3 fraction.** Recompute the fraction of clear
   cropland pixels with NDVI < 0.3 using only baseline scenes date-matched to
   the claim/scene date (the baseline DOY window, +/- 15 days) per taluka and
   year, instead of the whole 06-15..09-12 season window. Report the fraction
   with pixel counts per year, compare it with the whole-season fractions
   (21-85%), and check whether the 0.3 gate still over-excludes normal
   cropland near the claim date. Do not change the 0.3 threshold in this task.
2. **CHIRPS comparison.** For each taluka and year, compare the below-0.3
   cropland pixel fraction with CHIRPS rainfall in the same window (season
   total and anomaly against the 1991-2020 normal). Report the table and
   relationship (for example dry years vs normal years), and state whether
   low NDVI tracks rainfall deficits or occurs in normal years too. Do not
   change scoring or the 0.3 threshold in this task.
