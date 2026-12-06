dear ai assistant please convert this rough draft of a plan into a more complete proposal so we can iterate on it before implenting.

# new feature
an import and export feature.  previously we would do full processing (starting with masters, flats and many raw subs) then through our workflow (at approximately the stack_* stages) we would write files to a 'high value' dest directory in our 'processed' repo.

in that processed target directory we would create/reuse config toml files in .starbash subdir.  crucially: most (all?) stages after stack_* would be only using files inside that processed target directory to generate later output files (to that same directory).  for instance the starnet stuff, graxpert, stretching, thumbnails etc...

i'd like us to construct a plan for how we can reuse/share this code with a new 'process files we import from other sources' feature.  for this new feature the user will only have 'pre stacked' fit files similar to what the stack_* recipes would have made.  consider the example dir i've provided in private/import.

```
ls private/import 
'NGC 281 Ha.fit'  'NGC 281 Oiii.fit'  'NGC 281 Sii.fit'
```

in this case we have data similar to what our starbash-recipes/osc/stack_dual_duo.toml recipe would have generated.

## challenges

* the filenames probably came from internet posts.  (this one came from https://www.cloudynights.com/forums/topic/862495-process-my-data-thread/page/112/#findComment-14915640) so the naming might be a little off.  so notice how the sii, ha and oiii naming is slightly different than our current files? how do you think we should import these files into our doit/repo system?  it is important that recipes like starbash-recipes/palette/sho.toml can be triggered based on these files
* as part of the import/processing process of a directory like this well need to generate a .starbash subdir inside it with all our usual config/processing data
* this is a big refactoring so that we can elegantly reuse/share code for this new feature.  carefully read existing documentation when constructing your plan.
* the fit files provided by users might have useful metadata for you to extract target name etc... from the file.  when constructing the plan it is probably worth reading the fits headers from one of the three example files i provided.

## later stages

not now but soonish we'll add:

* an export feature which allows sharing a particular processed target (either our old target or ones that started an 'import').  possibly via a zip or via our existing 'publish github'.  this would allow other starbash users to download and reprocess
* no need to do the gui for this now - initially command line only
